from werkzeug.security import generate_password_hash

from database import db
from models import Item, User
from services import notification_service
from services.item_service import create_item


def _login_admin(client, app, csrf):
    with app.app_context():
        admin = User.query.filter_by(email="admin-notify@example.edu").first()
        if admin is None:
            admin = User(
                name="Notification Admin",
                email="admin-notify@example.edu",
                password=generate_password_hash("secure-password"),
                is_admin=True,
                email_verified=True,
            )
            db.session.add(admin)
            db.session.commit()
    return client.post(
        "/login",
        json={"email": "admin-notify@example.edu", "password": "secure-password"},
        headers={"X-CSRFToken": csrf},
    )


def _create_owner_item(app, email="owner-notify@example.edu", *, status="pending", item_type="lost", name="Blue bag"):
    with app.app_context():
        owner = User.query.filter_by(email=email).first()
        if owner is None:
            owner = User(
                name="Report Owner",
                email=email,
                password=generate_password_hash("secure-password"),
                email_verified=True,
            )
            db.session.add(owner)
            db.session.commit()
        item = create_item(owner.id, name, "Bags", item_type, "Blue", "Canvas bag", "Library", None, status)
        return item.id, owner.id


def test_notification_service_uses_verified_database_recipient_and_escapes_html(app, monkeypatch, caplog):
    sent = []
    monkeypatch.setattr(notification_service, "send_email", lambda *args, **kwargs: sent.append((args, kwargs)) or True)
    with app.app_context():
        owner = User(name="Owner <script>", email="owner@example.edu", password="hash", email_verified=True)
        db.session.add(owner)
        db.session.flush()
        item = Item(user_id=owner.id, item_name="Bag <img src=x>", category="Bags", type="lost", status="approved")
        db.session.add(item)
        db.session.commit()
        assert notification_service.send_item_approved(owner, item) is True

    assert len(sent) == 1
    args, kwargs = sent[0]
    assert args[0] == "owner@example.edu"
    assert "&lt;img" in args[2]
    assert "<img src=x>" not in args[2]
    assert "View your report" in kwargs["text_message"]
    assert "owner@example.edu" not in caplog.text


def test_notification_service_skips_unverified_or_invalid_recipient(app, monkeypatch):
    sent = []
    monkeypatch.setattr(notification_service, "send_email", lambda *args, **kwargs: sent.append(args) or True)
    with app.app_context():
        owner = User(name="Unverified", email="unverified@example.edu", password="hash", email_verified=False)
        db.session.add(owner)
        db.session.flush()
        item = Item(user_id=owner.id, item_name="Wallet", category="Other", type="lost", status="approved")
        db.session.add(item)
        db.session.commit()
        assert notification_service.send_item_approved(owner, item) is False
        owner.email = "invalid-address"
        db.session.commit()
        owner.email_verified = True
        db.session.commit()
        assert notification_service.send_item_approved(owner, item) is False
    assert sent == []


def test_item_submission_receipt_is_attempted_after_successful_commit(client, csrf, app, monkeypatch):
    observed = []

    def notification(owner, item):
        with app.app_context():
            persisted = db.session.get(Item, item.id)
            observed.append((owner.email, persisted.status, persisted.item_name))
        return True

    monkeypatch.setattr("app.send_item_submission_received", notification)
    _login_admin(client, app, csrf)
    response = client.post("/report", data={
        "name": "Reported wallet", "category": "Other", "type": "lost", "location": "Library",
        "description": "Brown wallet",
    }, headers={"X-CSRFToken": csrf})
    assert response.status_code == 201
    assert observed == [("admin-notify@example.edu", "pending", "Reported wallet")]


def test_item_submission_failure_sends_no_receipt(client, csrf, app, monkeypatch):
    sent = []
    monkeypatch.setattr("app.send_item_submission_received", lambda *args: sent.append(args) or True)
    monkeypatch.setattr("app.create_item", lambda **kwargs: (_ for _ in ()).throw(RuntimeError("test failure")))
    _login_admin(client, app, csrf)
    response = client.post("/report", data={
        "name": "Unstored wallet", "category": "Other", "type": "lost", "location": "Library",
        "description": "Brown wallet",
    }, headers={"X-CSRFToken": csrf})
    assert response.status_code == 500
    assert sent == []


def test_approval_notifies_owner_only_after_commit_and_repeat_does_not_notify(client, csrf, app, monkeypatch, register_user):
    register_user(email="approval-owner@example.edu")
    item_id, owner_id = _create_owner_item(app, "approval-owner@example.edu")
    notifications = []

    def approved(owner, item):
        with app.app_context():
            assert db.session.get(Item, item.id).status == "approved"
        notifications.append((owner.id, item.id))
        return True

    monkeypatch.setattr("app.send_item_approved", approved)
    assert _login_admin(client, app, csrf).status_code == 200
    first = client.post(f"/api/admin/verify/{item_id}", headers={"X-CSRFToken": csrf})
    repeated = client.post(f"/api/admin/verify/{item_id}", headers={"X-CSRFToken": csrf})
    assert first.status_code == 200
    assert repeated.status_code == 400
    assert notifications == [(owner_id, item_id)]


def test_approval_smtp_failure_does_not_undo_status(client, csrf, app, monkeypatch, register_user):
    register_user(email="approval-failure@example.edu")
    item_id, _ = _create_owner_item(app, "approval-failure@example.edu")
    monkeypatch.setattr(notification_service, "send_email", lambda *args, **kwargs: False)
    monkeypatch.setattr("app.send_item_approved", notification_service.send_item_approved)
    assert _login_admin(client, app, csrf).status_code == 200
    response = client.post(f"/api/admin/verify/{item_id}", headers={"X-CSRFToken": csrf})
    assert response.status_code == 200
    with app.app_context():
        assert db.session.get(Item, item_id).status == "approved"


def test_rejection_notifies_owner_and_failed_transition_sends_nothing(client, csrf, app, monkeypatch):
    item_id, owner_id = _create_owner_item(app, "reject-owner@example.edu")
    sent = []
    monkeypatch.setattr("app.send_item_rejected", lambda owner, item: sent.append((owner.id, item.id)) or True)
    assert _login_admin(client, app, csrf).status_code == 200
    assert client.post(f"/api/admin/reject/{item_id}", headers={"X-CSRFToken": csrf}).status_code == 200
    assert sent == [(owner_id, item_id)]
    assert client.post(f"/api/admin/reject/{item_id}", headers={"X-CSRFToken": csrf}).status_code == 400
    assert sent == [(owner_id, item_id)]


def test_rejection_smtp_failure_does_not_undo_rejection(client, csrf, app, monkeypatch):
    item_id, _ = _create_owner_item(app, "reject-failure@example.edu")
    monkeypatch.setattr(notification_service, "send_email", lambda *args, **kwargs: False)
    monkeypatch.setattr("app.send_item_rejected", notification_service.send_item_rejected)
    assert _login_admin(client, app, csrf).status_code == 200
    assert client.post(f"/api/admin/reject/{item_id}", headers={"X-CSRFToken": csrf}).status_code == 200
    with app.app_context():
        assert db.session.get(Item, item_id).status == "rejected"


def test_ai_recommendation_does_not_send_match_email_and_failed_confirmation_sends_none(
    client, csrf, app, monkeypatch,
):
    item_a, owner_a = _create_owner_item(app, "match-owner-a@example.edu", status="approved", item_type="lost")
    item_b, owner_b = _create_owner_item(app, "match-owner-b@example.edu", status="approved", item_type="found", name="Blue bag")
    notifications = []
    monkeypatch.setattr("app.send_match_confirmed", lambda *args: notifications.append(args) or True)
    assert _login_admin(client, app, csrf).status_code == 200
    assert client.get(f"/api/admin/matches/{item_a}").status_code == 200
    assert notifications == []
    failed = client.post(f"/api/admin/confirm-match/{item_a}/99999", headers={"X-CSRFToken": csrf})
    assert failed.status_code == 404
    assert notifications == []
    assert owner_a != owner_b


def test_confirmed_match_notifies_both_owners_after_commit_and_failure_does_not_rollback(
    client, csrf, app, monkeypatch,
):
    item_a, owner_a = _create_owner_item(app, "confirmed-a@example.edu", status="approved", item_type="lost")
    item_b, owner_b = _create_owner_item(app, "confirmed-b@example.edu", status="approved", item_type="found", name="Blue bag")
    notifications = []

    def notify(owner, own_item, other_item):
        with app.app_context():
            assert db.session.get(Item, own_item.id).status == "matched"
            assert db.session.get(Item, other_item.id).status == "matched"
        notifications.append((owner.id, own_item.id, other_item.id))
        return False

    monkeypatch.setattr("app.send_match_confirmed", notify)
    assert _login_admin(client, app, csrf).status_code == 200
    response = client.post(f"/api/admin/confirm-match/{item_a}/{item_b}", headers={"X-CSRFToken": csrf})
    assert response.status_code == 200
    assert {row[0] for row in notifications} == {owner_a, owner_b}
    assert len(notifications) == 2
    repeated = client.post(f"/api/admin/confirm-match/{item_a}/{item_b}", headers={"X-CSRFToken": csrf})
    assert repeated.status_code == 400
    assert len(notifications) == 2
    with app.app_context():
        assert db.session.get(Item, item_a).status == "matched"
        assert db.session.get(Item, item_b).status == "matched"


def test_same_owner_confirmed_match_sends_only_one_email(client, csrf, app, monkeypatch):
    item_a, owner_id = _create_owner_item(app, "same-owner@example.edu", status="approved", item_type="lost")
    item_b, _ = _create_owner_item(app, "same-owner@example.edu", status="approved", item_type="found", name="Blue bag")
    notifications = []
    monkeypatch.setattr("app.send_match_confirmed", lambda owner, own, other: notifications.append(owner.id) or True)
    assert _login_admin(client, app, csrf).status_code == 200
    assert client.post(f"/api/admin/confirm-match/{item_a}/{item_b}", headers={"X-CSRFToken": csrf}).status_code == 200
    assert notifications == [owner_id]


def test_resolution_notifies_only_owner_of_report_resolved_and_is_not_duplicated(client, csrf, app, monkeypatch):
    item_a, owner_a = _create_owner_item(app, "resolve-a@example.edu", status="matched", item_type="lost")
    item_b, owner_b = _create_owner_item(app, "resolve-b@example.edu", status="matched", item_type="found", name="Blue bag")
    notified = []
    monkeypatch.setattr("app.send_item_resolved", lambda owner, item: notified.append((owner.id, item.id)) or True)
    assert _login_admin(client, app, csrf).status_code == 200
    assert client.post(f"/api/admin/resolve/{item_a}", headers={"X-CSRFToken": csrf}).status_code == 200
    assert client.post(f"/api/admin/resolve/{item_a}", headers={"X-CSRFToken": csrf}).status_code == 400
    assert notified == [(owner_a, item_a)]
    with app.app_context():
        assert db.session.get(Item, item_b).status == "matched"
    assert client.post(f"/api/admin/resolve/{item_b}", headers={"X-CSRFToken": csrf}).status_code == 200
    assert notified == [(owner_a, item_a), (owner_b, item_b)]


def test_resolution_smtp_failure_does_not_undo_status(client, csrf, app, monkeypatch):
    item_id, _ = _create_owner_item(app, "resolve-failure@example.edu", status="approved")
    monkeypatch.setattr(notification_service, "send_email", lambda *args, **kwargs: False)
    monkeypatch.setattr("app.send_item_resolved", notification_service.send_item_resolved)
    assert _login_admin(client, app, csrf).status_code == 200
    assert client.post(f"/api/admin/resolve/{item_id}", headers={"X-CSRFToken": csrf}).status_code == 200
    with app.app_context():
        assert db.session.get(Item, item_id).status == "resolved"


def test_notification_endpoint_authorization_and_csrf_remain_active(client, csrf, register_user, app, monkeypatch):
    item_id, _ = _create_owner_item(app, "authorized-owner@example.edu")
    sent = []
    monkeypatch.setattr("app.send_item_approved", lambda *args: sent.append(args) or True)
    assert register_user().status_code == 202
    assert client.post(
        "/login", json={"email": "user@example.edu", "password": "secure-password"},
        headers={"X-CSRFToken": csrf},
    ).status_code == 200
    assert client.post(f"/api/admin/verify/{item_id}", headers={"X-CSRFToken": csrf}).status_code == 403
    assert sent == []
