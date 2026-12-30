import io

import numpy as np
import pytest
from PIL import Image
from sqlalchemy import inspect

from database import db
from models import Item, ItemEmbedding, MatchFeedback, User
from services import matching_service
from services.embedding_service import EMBEDDING_PROFILE, save_embedding
from services.item_service import create_item, delete_item
from werkzeug.security import generate_password_hash


def test_app_starts_with_temporary_sqlite(client, app):
    assert app.config["SQLALCHEMY_DATABASE_URI"].startswith("sqlite:///")
    assert client.get("/").status_code == 200


def test_factory_does_not_create_or_migrate_tables(tmp_path):
    path = tmp_path / "factory-only.db"
    app = __import__("app").create_app({
        "TESTING": True, "SECRET_KEY": "factory-test", "SQLALCHEMY_DATABASE_URI": f"sqlite:///{path.as_posix()}",
        "UPLOAD_FOLDER": str(tmp_path / "factory-uploads"),
    })
    with app.app_context():
        assert inspect(db.engine).get_table_names() == []


def test_all_state_changing_routes_require_csrf(client):
    routes = [
        ("/register", {"json": {}}), ("/login", {"json": {}}), ("/logout", {}),
        ("/verify-email", {"data": {}}), ("/resend-verification", {"data": {}}),
        ("/report", {"data": {}}), ("/contact", {"json": {}}),
        ("/items/1/edit", {"data": {}}), ("/items/1/delete", {}),
        ("/api/admin/verify/1", {}), ("/api/admin/reject/1", {}),
        ("/api/admin/confirm-match/1/2", {}), ("/api/admin/resolve/1", {}),
        ("/api/admin/embeddings/regenerate", {"json": {}}),
        ("/api/admin/feedback", {"json": {}}),
    ]
    for path, kwargs in routes:
        response = client.post(path, **kwargs)
        assert response.status_code == 400, path


def test_non_object_json_is_rejected(client, csrf):
    headers = {"X-CSRFToken": csrf}
    for path in ("/register", "/login", "/contact"):
        response = client.post(path, json=["unexpected", "array"], headers=headers)
        assert response.status_code == 400, path
        assert response.is_json


def test_registration_and_login(client, csrf, register_user):
    assert register_user().status_code == 202
    response = client.post("/login", json={"email": "user@example.edu", "password": "secure-password"}, headers={"X-CSRFToken": csrf})
    assert response.status_code == 200
    assert client.get("/api/my-items").status_code == 200
    assert client.post("/logout", headers={"X-CSRFToken": csrf}).status_code == 302
    assert client.get("/api/my-items").status_code == 401


def test_csrf_and_admin_authorization(client, csrf, register_user):
    assert client.post("/register", json={"email": "a@b.edu", "name": "A", "password": "secure-password"}).status_code == 400
    register_user()
    client.post("/login", json={"email": "user@example.edu", "password": "secure-password"}, headers={"X-CSRFToken": csrf})
    response = client.get("/api/admin/matches/1")
    assert response.status_code == 403
    assert response.is_json


def test_item_report_validation(client, csrf, register_user):
    register_user()
    client.post("/login", json={"email": "user@example.edu", "password": "secure-password"}, headers={"X-CSRFToken": csrf})
    response = client.post("/report", data={"name": "Phone", "category": "Electronics", "type": "maybe", "location": "Library", "description": "Black phone"}, headers={"X-CSRFToken": csrf})
    assert response.status_code == 400
    response = client.post("/report", data={"name": "Phone", "category": "Electronics", "type": "lost", "location": "Library", "description": "Black phone"}, headers={"X-CSRFToken": csrf})
    assert response.status_code == 201


def test_upload_validation(client, csrf, register_user, app):
    register_user()
    client.post("/login", json={"email": "user@example.edu", "password": "secure-password"}, headers={"X-CSRFToken": csrf})
    fields = {"name": "Phone", "category": "Electronics", "type": "lost", "location": "Library", "description": "Black phone"}
    invalid = client.post("/report", data={**fields, "image": (io.BytesIO(b"not an image"), "fake.png")}, headers={"X-CSRFToken": csrf}, content_type="multipart/form-data")
    assert invalid.status_code == 400
    image = Image.new("RGB", (16, 16), "red")
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    valid = client.post("/report", data={**fields, "image": (io.BytesIO(stream.getvalue()), "photo.png")}, headers={"X-CSRFToken": csrf}, content_type="multipart/form-data")
    assert valid.status_code == 201
    with app.app_context():
        item = db.session.get(Item, valid.json["item_id"])
        image_url = f"/items/{item.id}/image"
    oversized_image = Image.new("RGB", (2001, 1000), "blue")
    oversized_stream = io.BytesIO()
    oversized_image.save(oversized_stream, format="PNG")
    oversized = client.post("/report", data={**fields, "image": (io.BytesIO(oversized_stream.getvalue()), "large.png")}, headers={"X-CSRFToken": csrf}, content_type="multipart/form-data")
    assert oversized.status_code == 400
    assert client.get(image_url).status_code == 200
    client.post("/logout", headers={"X-CSRFToken": csrf})
    assert client.get(image_url).status_code == 404


def test_matching_parameter_and_embedding_validation(app):
    with app.app_context():
        with pytest.raises(ValueError):
            matching_service.find_matches(1, threshold=1.1)
        with pytest.raises(ValueError):
            matching_service.find_matches(1, weights={"name": -1})
        with pytest.raises(ValueError):
            matching_service.find_matches(1, top_k=0)
        assert matching_service.load_embedding(999) is None


def test_matching_only_returns_approved_opposite_type(app):
    with app.app_context():
        user = User(name="Match User", email="match@example.edu", password="hash")
        db.session.add(user)
        db.session.commit()
        current = create_item(user.id, "Black phone", "Electronics", "lost", "Black", "Phone", "Library", None, "approved")
        eligible = create_item(user.id, "Phone", "Electronics", "found", "Black", "Phone", "Library", None, "approved")
        create_item(user.id, "Black phone", "Electronics", "lost", "Black", "Phone", "Library", None, "approved")
        matches = matching_service.find_matches(current.id, threshold=0, weights={
            "name": 1, "semantic": 1, "category": 1, "location": 1, "color": 1, "image": 1,
        })
        assert [result["item"].id for result in matches] == [eligible.id]
        assert matches[0]["combined_score"] >= 0


def test_invalid_embedding_data_is_ignored(app):
    with app.app_context():
        user = User(name="Embedding User", email="embedding@example.edu", password="hash")
        db.session.add(user)
        db.session.flush()
        item = Item(user_id=user.id, item_name="Phone", category="Electronics", type="lost", status="active")
        db.session.add(item)
        db.session.flush()
        db.session.add(ItemEmbedding(item_id=item.id, embedding=b"short", model_name="all-MiniLM-L6-v2"))
        db.session.commit()
        assert matching_service.load_embedding(item.id) is None


def test_item_embedding_transaction_rolls_back(app, monkeypatch):
    with app.app_context():
        user = User(name="Rollback User", email="rollback@example.edu", password="hash")
        db.session.add(user)
        db.session.commit()
        monkeypatch.setattr("services.embedding_service.generate_embedding", lambda item: (_ for _ in ()).throw(RuntimeError("model unavailable")))
        with pytest.raises(RuntimeError):
            create_item(user.id, "Phone", "Electronics", "lost", "Black", "Phone", "Library", None)
        assert Item.query.count() == 0


def test_failed_embedding_generation_preserves_existing_embedding(app, monkeypatch):
    with app.app_context():
        user = User(name="Profile User", email="profile@example.edu", password="hash")
        db.session.add(user)
        db.session.flush()
        item = Item(user_id=user.id, item_name="Wallet", category="Accessories", type="lost", status="approved")
        db.session.add(item)
        db.session.flush()
        original_bytes = np.ones(384, dtype=np.float32).tobytes()
        existing = ItemEmbedding(item_id=item.id, embedding=original_bytes, model_name=EMBEDDING_PROFILE)
        db.session.add(existing)
        db.session.commit()

        monkeypatch.setattr("services.embedding_service.generate_embedding", lambda item: (_ for _ in ()).throw(RuntimeError("generation failed")))
        with pytest.raises(RuntimeError):
            save_embedding(item)

        db.session.expire_all()
        refreshed = ItemEmbedding.query.filter_by(item_id=item.id).one()
        assert refreshed.embedding == original_bytes
        assert refreshed.model_name == EMBEDDING_PROFILE


@pytest.mark.parametrize(
    ("current_type", "candidate_type"),
    [("Lost", "Found"), ("LOST", "FOUND"), ("lost", "found"),
     ("Lost", "FOUND"), ("LOST", "found"), ("lost", "Found")],
)
def test_admin_matching_api_preserves_response_and_confirms_mixed_case_types(
    client, csrf, app, monkeypatch, current_type, candidate_type,
):
    monkeypatch.setattr("app.send_email", lambda *args, **kwargs: None)
    with app.app_context():
        admin = User(name="Matching Admin", email="matching-admin@example.edu", password=generate_password_hash("secure-password"), is_admin=True, email_verified=True)
        db.session.add(admin)
        db.session.flush()
        current = Item(
            user_id=admin.id, item_name="Blue backpack", category="Bags", type=current_type,
            color="Blue", location="North Library", status="approved",
        )
        candidate = Item(
            user_id=admin.id, item_name="Blue backpack", category="Bags", type=candidate_type,
            color="Blue", location="North Library", status="approved",
        )
        db.session.add_all([current, candidate])
        db.session.flush()
        vector = np.zeros(384, dtype=np.float32)
        vector[0] = 1.0
        db.session.add_all([
            ItemEmbedding(item_id=current.id, embedding=vector.tobytes(), model_name=EMBEDDING_PROFILE),
            ItemEmbedding(item_id=candidate.id, embedding=vector.tobytes(), model_name=EMBEDDING_PROFILE),
        ])
        current_id, candidate_id = current.id, candidate.id
        db.session.commit()

    login = client.post(
        "/login",
        json={"email": "matching-admin@example.edu", "password": "secure-password"},
        headers={"X-CSRFToken": csrf},
    )
    assert login.status_code == 200

    response = client.get(f"/api/admin/matches/{current_id}")
    assert response.status_code == 200
    match = response.json["matches"][0]
    assert match["item_id"] == candidate_id
    assert match["similarity"] == match["score"]
    assert 0 <= match["similarity"] <= 100
    assert set(match["components"]) == {"name", "semantic", "category", "location", "color", "image"}
    assert all(isinstance(value, (int, float)) for value in match["components"].values())
    assert isinstance(match["explanation"], list)
    assert match["explanation_details"]["evidence_classification"] == match["evidence_classification"]
    assert len(match["explanation_details"]["signals"]) == 6
    assert "matching-admin@example.edu" not in match["explanation_details"]["summary"]
    assert match["evidence_classification"] == "Strong evidence"

    confirmed = client.post(
        f"/api/admin/confirm-match/{current_id}/{candidate_id}",
        headers={"X-CSRFToken": csrf},
    )
    assert confirmed.status_code == 200
    with app.app_context():
        assert db.session.get(Item, current_id).status == "matched"
        assert db.session.get(Item, candidate_id).status == "matched"


def test_new_embedding_uses_versioned_profile(app, monkeypatch):
    with app.app_context():
        user = User(name="New Profile User", email="new-profile@example.edu", password="hash")
        db.session.add(user)
        db.session.flush()
        item = Item(user_id=user.id, item_name="Wallet", category="Accessories", type="lost", status="approved")
        db.session.add(item)
        db.session.flush()
        monkeypatch.setattr("services.embedding_service.generate_embedding", lambda item: np.ones(384, dtype=np.float32))
        save_embedding(item)
        db.session.commit()
        record = ItemEmbedding.query.filter_by(item_id=item.id).one()
        assert record.model_name == EMBEDDING_PROFILE


def test_admin_matching_component_template_labels_unavailable_signals():
    template = (__import__("pathlib").Path(__file__).resolve().parents[1] / "templates" / "admin_items.html").read_text(encoding="utf-8")
    assert "availability[key] === false ? `${key}: Unavailable`" in template
    assert "`${key}: ${value}%`" in template


def test_item_deletion_removes_dependent_rows(app):
    with app.app_context():
        user = User(name="Delete User", email="delete@example.edu", password="hash")
        db.session.add(user)
        db.session.flush()
        item = Item(user_id=user.id, item_name="Phone", category="Electronics", type="lost", status="pending")
        db.session.add(item)
        db.session.flush()
        item_id = item.id
        db.session.add(ItemEmbedding(item_id=item_id, embedding=b"embedding", model_name="test-model"))
        paired = Item(user_id=user.id, item_name="Phone", category="Electronics", type="found", status="pending")
        db.session.add(paired)
        db.session.flush()
        feedback = MatchFeedback(item_a_id=item_id, item_b_id=paired.id, accepted=False)
        db.session.add(feedback)
        db.session.commit()
        db.session.expunge_all()
        delete_item(item_id)
        assert db.session.get(Item, item_id) is None
        assert ItemEmbedding.query.filter_by(item_id=item_id).count() == 0
        assert MatchFeedback.query.filter((MatchFeedback.item_a_id == item_id) | (MatchFeedback.item_b_id == item_id)).count() == 0


def test_admin_api_rejects_invalid_feedback(client, csrf, register_user, app):
    register_user()
    with app.app_context():
        user = User.query.filter_by(email="user@example.edu").first()
        user.is_admin = True
        db.session.commit()
    client.post("/login", json={"email": "user@example.edu", "password": "secure-password"}, headers={"X-CSRFToken": csrf})
    response = client.post("/api/admin/feedback", json={"item_id": "1", "match_id": 2, "accepted": "false"}, headers={"X-CSRFToken": csrf})
    assert response.status_code == 400
    assert response.is_json


def test_user_dashboard_edit_and_ownership(client, csrf, register_user, app):
    register_user()
    client.post("/login", json={"email": "user@example.edu", "password": "secure-password"}, headers={"X-CSRFToken": csrf})
    created = client.post("/report", data={
        "name": "Blue bottle", "category": "Other", "type": "lost", "location": "Library",
        "description": "Steel bottle", "item_date": "2025-10-21",
    }, headers={"X-CSRFToken": csrf})
    assert created.status_code == 201
    item_id = created.json["item_id"]
    assert client.get("/dashboard").status_code == 200
    assert client.get(f"/items/{item_id}").status_code == 200
    edited = client.post(f"/items/{item_id}/edit", data={
        "name": "Blue steel bottle", "category": "Other", "type": "lost", "location": "Library",
        "description": "Updated details", "item_date": "2025-10-22", "status": "approved",
    }, headers={"X-CSRFToken": csrf})
    assert edited.status_code == 200
    with app.app_context():
        item = db.session.get(Item, item_id)
        assert item.item_name == "Blue steel bottle"
        assert item.status == "pending"
        assert item.item_date.isoformat() == "2025-10-22"
        other = User(name="Other", email="other@example.edu", password=generate_password_hash("secure-password"))
        db.session.add(other)
        db.session.commit()
        other_id = other.id
    with app.app_context():
        other_item = create_item(other_id, "Other item", "Other", "found", "", "Details", "Hall", None)
        other_item_id = other_item.id
    assert client.get(f"/items/{other_item_id}/edit").status_code == 404
    assert client.post(f"/items/{other_item_id}/delete", headers={"X-CSRFToken": csrf}).status_code == 404
    assert client.post(f"/items/{item_id}/delete", headers={"X-CSRFToken": csrf}).status_code == 302
    with app.app_context():
        assert db.session.get(Item, item_id) is None


def test_admin_approval_rejection_and_resolution_transitions(client, csrf, register_user, app):
    register_user()
    with app.app_context():
        user = User.query.filter_by(email="user@example.edu").first()
        user.is_admin = True
        db.session.commit()
        approved_item = create_item(user.id, "Approved item", "Other", "lost", "", "Details", "Hall", None)
        rejected_item = create_item(user.id, "Rejected item", "Other", "found", "", "Details", "Hall", None)
        approved_id, rejected_id = approved_item.id, rejected_item.id
    client.post("/login", json={"email": "user@example.edu", "password": "secure-password"}, headers={"X-CSRFToken": csrf})
    assert client.post(f"/api/admin/verify/{approved_id}", headers={"X-CSRFToken": csrf}).status_code == 200
    assert client.post(f"/api/admin/verify/{approved_id}", headers={"X-CSRFToken": csrf}).status_code == 400
    assert client.post(f"/api/admin/reject/{rejected_id}", headers={"X-CSRFToken": csrf}).status_code == 200
    assert client.post(f"/api/admin/verify/{rejected_id}", headers={"X-CSRFToken": csrf}).status_code == 400
    assert client.post(f"/api/admin/resolve/{approved_id}", headers={"X-CSRFToken": csrf}).status_code == 200
    assert client.post(f"/api/admin/resolve/{approved_id}", headers={"X-CSRFToken": csrf}).status_code == 400
    with app.app_context():
        assert db.session.get(Item, rejected_id).status == "rejected"
        assert db.session.get(Item, approved_id).status == "resolved"


def test_browse_filters_and_pagination(client, app):
    with app.app_context():
        user = User(name="Search User", email="search@example.edu", password="hash")
        db.session.add(user)
        db.session.flush()
        for number in range(13):
            db.session.add(Item(user_id=user.id, item_name=f"Blue bag {number}", category="Bags", type="lost",
                                description="canvas school bag", location="North Library", status="approved"))
        db.session.add(Item(user_id=user.id, item_name="Hidden pending", category="Bags", type="lost",
                            description="canvas school bag", location="North Library", status="pending"))
        db.session.add(Item(user_id=user.id, item_name="Red bottle", category="Other", type="found",
                            description="steel bottle", location="South Hall", status="approved"))
        db.session.commit()
    first = client.get("/browse?q=canvas&type=lost&category=Bags&location=North")
    second = client.get("/browse?q=canvas&type=lost&category=Bags&location=North&page=2")
    assert first.status_code == second.status_code == 200
    assert first.data.count(b"Blue bag") == 12
    assert b"Hidden pending" not in first.data
    assert b"Page 1 of 2" in first.data
    assert b"Page 2 of 2" in second.data
    assert client.get("/browse?type=anything").status_code == 400
