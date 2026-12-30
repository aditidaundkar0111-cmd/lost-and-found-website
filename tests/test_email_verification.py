from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from urllib.parse import urlparse

from sqlalchemy.dialects import mysql, sqlite
from sqlalchemy.schema import CreateTable
from werkzeug.security import generate_password_hash

from database import db
from models import EmailVerificationToken, User
from services import email_service
from services.email_verification_service import (
    create_verification_token,
    get_valid_verification_token,
    token_digest,
    utc_now_naive,
    verify_email,
)


def _register(client, csrf, email="verify-user@example.edu"):
    return client.post(
        "/register",
        json={"name": "Verify User", "email": email, "password": "secure-password"},
        headers={"X-CSRFToken": csrf},
    )


def _extract_token(url):
    return urlparse(url).fragment


def test_registration_creates_unverified_user_and_sends_verification_email(
    client, csrf, app, monkeypatch,
):
    sent = []
    monkeypatch.setattr(
        "app.send_verification_email",
        lambda recipient, url, expiry_hours: sent.append((recipient, url, expiry_hours)) or True,
    )

    response = _register(client, csrf)

    assert response.status_code == 202
    assert response.json["verification_required"] is True
    assert "verification" in response.json["message"].lower()
    assert len(sent) == 1
    recipient, verification_url, expiry_hours = sent[0]
    assert recipient == "verify-user@example.edu"
    assert expiry_hours == 24
    raw_token = _extract_token(verification_url)
    assert raw_token
    assert raw_token not in response.get_data(as_text=True)
    assert raw_token not in verification_url.split("#", 1)[0]

    with app.app_context():
        user = User.query.filter_by(email=recipient).one()
        token = EmailVerificationToken.query.filter_by(user_id=user.id).one()
        assert user.email_verified is False
        assert token.token_hash == token_digest(raw_token)
        assert raw_token != token.token_hash
        assert token.expires_at - token.created_at == timedelta(hours=24)


def test_duplicate_registration_uses_same_generic_response(client, csrf, monkeypatch):
    sent = []
    monkeypatch.setattr("app.send_verification_email", lambda *args, **kwargs: sent.append(args) or True)
    first = _register(client, csrf)
    duplicate = _register(client, csrf)

    assert first.status_code == duplicate.status_code == 202
    assert first.json == duplicate.json
    assert len(sent) == 1


def test_get_does_not_consume_token_and_valid_post_verifies_once(client, csrf, app, monkeypatch):
    urls = []
    monkeypatch.setattr("app.send_verification_email", lambda recipient, url, expiry_hours: urls.append(url) or True)
    assert _register(client, csrf).status_code == 202
    token = _extract_token(urls[0])

    opened = client.get(f"/verify-email#{token}")
    assert opened.status_code == 200
    assert token not in opened.get_data(as_text=True)
    with app.app_context():
        record = EmailVerificationToken.query.one()
        assert record.used_at is None
        assert User.query.one().email_verified is False

    verified = client.post("/verify-email", data={"token": token}, headers={"X-CSRFToken": csrf})
    replay = client.post("/verify-email", data={"token": token}, headers={"X-CSRFToken": csrf})
    assert verified.status_code == 200
    assert b"Email verified" in verified.data
    assert replay.status_code == 400
    with app.app_context():
        assert User.query.one().email_verified is True
        assert EmailVerificationToken.query.one().used_at is not None


def test_invalid_and_expired_verification_tokens_are_rejected(client, csrf, app, monkeypatch):
    urls = []
    monkeypatch.setattr("app.send_verification_email", lambda recipient, url, expiry_hours: urls.append(url) or True)
    assert _register(client, csrf).status_code == 202
    assert client.post(
        "/verify-email", data={"token": "not-a-valid-token"}, headers={"X-CSRFToken": csrf}
    ).status_code == 400
    with app.app_context():
        record = EmailVerificationToken.query.one()
        record.expires_at = utc_now_naive() - timedelta(seconds=1)
        db.session.commit()
    expired = client.post(
        "/verify-email", data={"token": _extract_token(urls[0])}, headers={"X-CSRFToken": csrf}
    )
    assert expired.status_code == 400
    with app.app_context():
        assert User.query.one().email_verified is False


def test_resend_invalidates_previous_token_and_hides_account_state(client, csrf, app, monkeypatch):
    sent = []
    monkeypatch.setattr("app.send_verification_email", lambda recipient, url, expiry_hours: sent.append((recipient, url)) or True)
    registration = _register(client, csrf)
    first_token = _extract_token(sent[0][1])
    resend = client.post(
        "/resend-verification", data={"email": "verify-user@example.edu"}, headers={"X-CSRFToken": csrf}
    )
    unknown = client.post(
        "/resend-verification", data={"email": "unknown@example.edu"}, headers={"X-CSRFToken": csrf}
    )
    assert registration.status_code == 202
    assert resend.status_code == unknown.status_code == 200
    assert resend.get_data(as_text=True) == unknown.get_data(as_text=True)
    assert len(sent) == 2
    second_token = _extract_token(sent[1][1])
    assert second_token != first_token
    invalidated_replay = client.post(
        "/verify-email", data={"token": first_token}, headers={"X-CSRFToken": csrf}
    )
    assert invalidated_replay.status_code == 400

    with app.app_context():
        records = EmailVerificationToken.query.order_by(EmailVerificationToken.id).all()
        assert len(records) == 2
        assert records[0].invalidated_at is not None
        assert records[1].invalidated_at is None
        assert get_valid_verification_token(first_token) is None
        assert get_valid_verification_token(second_token) is not None


def test_resend_response_is_generic_for_verified_users(client, csrf, app, monkeypatch):
    monkeypatch.setattr("app.send_verification_email", lambda *args, **kwargs: True)
    with app.app_context():
        db.session.add(User(
            name="Verified User",
            email="verified@example.edu",
            password=generate_password_hash("secure-password"),
            email_verified=True,
        ))
        db.session.commit()

    unknown = client.post(
        "/resend-verification", data={"email": "nobody@example.edu"}, headers={"X-CSRFToken": csrf}
    )
    verified = client.post(
        "/resend-verification", data={"email": "verified@example.edu"}, headers={"X-CSRFToken": csrf}
    )
    assert unknown.status_code == verified.status_code == 200
    assert unknown.get_data(as_text=True) == verified.get_data(as_text=True)


def test_resend_account_and_ip_throttles(client, csrf, app, monkeypatch):
    sent = []
    monkeypatch.setattr("app.send_verification_email", lambda recipient, url, expiry_hours: sent.append(url) or True)
    assert _register(client, csrf).status_code == 202
    app.config["EMAIL_VERIFICATION_ACCOUNT_RATE_LIMIT"] = 1
    first = client.post(
        "/resend-verification", data={"email": "verify-user@example.edu"}, headers={"X-CSRFToken": csrf}
    )
    limited_account = client.post(
        "/resend-verification", data={"email": "verify-user@example.edu"}, headers={"X-CSRFToken": csrf}
    )
    assert first.status_code == limited_account.status_code == 200
    assert first.get_data(as_text=True) == limited_account.get_data(as_text=True)
    assert len(sent) == 2

    app.config["EMAIL_VERIFICATION_IP_RATE_LIMIT"] = 1
    limited_ip = client.post(
        "/resend-verification", data={"email": "unknown@example.edu"}, headers={"X-CSRFToken": csrf}
    )
    assert limited_ip.status_code == 429
    assert b"If an unverified account exists" in limited_ip.data


def test_unverified_login_denied_verified_user_and_admin_can_log_in(client, csrf, app):
    with app.app_context():
        db.session.add_all([
            User(name="Unverified", email="unverified@example.edu", password=generate_password_hash("secure-password")),
            User(name="Verified Admin", email="admin-verified@example.edu", password=generate_password_hash("secure-password"), is_admin=True, email_verified=True),
        ])
        db.session.commit()

    denied = client.post(
        "/login", json={"email": "unverified@example.edu", "password": "secure-password"}, headers={"X-CSRFToken": csrf}
    )
    assert denied.status_code == 403
    assert denied.json["verification_required"] is True
    with client.session_transaction() as session:
        assert "user_email" not in session
    admin_login = client.post(
        "/login", json={"email": "admin-verified@example.edu", "password": "secure-password"}, headers={"X-CSRFToken": csrf}
    )
    assert admin_login.status_code == 200
    assert client.get("/admin/dashboard").status_code == 200


def test_smtp_failure_keeps_account_unverified_and_invalidates_token(client, csrf, app, monkeypatch):
    monkeypatch.setattr("app.send_verification_email", lambda *args, **kwargs: False)
    response = _register(client, csrf)
    assert response.status_code == 202
    assert response.json["message"]
    with app.app_context():
        user = User.query.one()
        token = EmailVerificationToken.query.one()
        assert user.email_verified is False
        assert token.invalidated_at is not None


def test_resend_smtp_failure_invalidates_old_and_new_tokens_and_can_retry(
    client, csrf, app, monkeypatch, caplog,
):
    sent = []
    monkeypatch.setattr(
        "app.send_verification_email",
        lambda recipient, url, expiry_hours: sent.append(url) or True,
    )
    assert _register(client, csrf).status_code == 202
    first_token = _extract_token(sent[0])

    caplog.clear()
    failed_urls = []
    monkeypatch.setattr(
        "app.send_verification_email",
        lambda recipient, url, expiry_hours: failed_urls.append(url) or False,
    )
    failed = client.post(
        "/resend-verification", data={"email": "verify-user@example.edu"}, headers={"X-CSRFToken": csrf}
    )
    assert failed.status_code == 200
    with app.app_context():
        user = User.query.one()
        records = EmailVerificationToken.query.order_by(EmailVerificationToken.id).all()
        failed_token = records[-1]
        assert user.email_verified is False
        assert records[0].invalidated_at is not None
        assert failed_token.invalidated_at is not None
        assert get_valid_verification_token(first_token) is None
        failed_raw = _extract_token(failed_urls[0])
        assert get_valid_verification_token(failed_raw) is None

    # SMTP diagnostics and route logs must not include a verification URL/token.
    assert failed_raw not in caplog.text
    assert "verify-user@example.edu" not in caplog.text
    assert "verify-email#" not in caplog.text

    monkeypatch.setattr(
        "app.send_verification_email",
        lambda recipient, url, expiry_hours: sent.append(url) or True,
    )
    retried = client.post(
        "/resend-verification", data={"email": "verify-user@example.edu"}, headers={"X-CSRFToken": csrf}
    )
    assert retried.status_code == 200
    assert len(sent) == 2
    with app.app_context():
        records = EmailVerificationToken.query.order_by(EmailVerificationToken.id).all()
        assert records[-1].invalidated_at is None
        assert get_valid_verification_token(_extract_token(sent[-1])) is not None


def test_concurrent_token_issuance_leaves_only_one_active_token(app):
    with app.app_context():
        user = User(name="Concurrent", email="concurrent@example.edu", password="hash")
        db.session.add(user)
        db.session.commit()
        user_id = user.id

    start = Barrier(2)

    def issue_token():
        with app.app_context():
            start.wait(timeout=5)
            return create_verification_token(user_id)[0]

    with ThreadPoolExecutor(max_workers=2) as executor:
        raw_tokens = list(executor.map(lambda _: issue_token(), range(2)))

    with app.app_context():
        records = EmailVerificationToken.query.filter_by(user_id=user_id).all()
        active = [record for record in records if record.used_at is None and record.invalidated_at is None]
        assert len(records) == 2
        assert len(active) == 1
        assert sum(get_valid_verification_token(token) is not None for token in raw_tokens) == 1


def test_concurrent_consumption_verifies_account_once(app):
    with app.app_context():
        user = User(name="Concurrent Verify", email="concurrent-verify@example.edu", password="hash")
        db.session.add(user)
        db.session.commit()
        user_id = user.id
        raw_token, _ = create_verification_token(user_id)

    start = Barrier(2)

    def consume_token():
        with app.app_context():
            start.wait(timeout=5)
            return verify_email(raw_token)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: consume_token(), range(2)))

    assert sorted(results) == [False, True]
    with app.app_context():
        assert db.session.get(User, user_id).email_verified is True
        token = EmailVerificationToken.query.filter_by(user_id=user_id).one()
        assert token.used_at is not None


def test_verification_routes_require_csrf(client):
    assert client.post("/verify-email", data={"token": "anything"}).status_code == 400
    assert client.post("/resend-verification", data={"email": "user@example.edu"}).status_code == 400


def test_verification_email_renders_plain_text_and_html_with_shared_sender(app, monkeypatch):
    captured = {}

    def fake_send_email(recipient, subject, html, *, text_message=None):
        captured.update(recipient=recipient, subject=subject, html=html, text=text_message)
        return True

    monkeypatch.setattr(email_service, "send_email", fake_send_email)
    with app.app_context():
        assert email_service.send_verification_email(
            "safe@example.edu", "https://test.example.edu/verify-email#test-token", expiry_hours=24
        ) is True
    assert captured["recipient"] == "safe@example.edu"
    assert "test-token" in captured["html"]
    assert "test-token" in captured["text"]
    assert "24 hours" in captured["text"]


def test_verification_token_table_compiles_for_sqlite_and_mysql():
    sqlite_sql = str(CreateTable(EmailVerificationToken.__table__).compile(dialect=sqlite.dialect()))
    mysql_sql = str(CreateTable(EmailVerificationToken.__table__).compile(dialect=mysql.dialect()))
    for sql in (sqlite_sql, mysql_sql):
        assert "email_verification_tokens" in sql
        assert "REFERENCES users (id) ON DELETE CASCADE" in sql
        assert "UNIQUE (token_hash)" in sql
