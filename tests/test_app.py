import io

import pytest
from PIL import Image
from sqlalchemy import inspect

from database import db
from models import Item, ItemEmbedding, MatchFeedback, User
from services import matching_service
from services.item_service import create_item, delete_item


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
        ("/report", {"data": {}}), ("/contact", {"json": {}}),
        ("/api/admin/verify/1", {}), ("/api/admin/reject/1", {}),
        ("/api/admin/confirm-match/1/2", {}), ("/api/admin/feedback", {"json": {}}),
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
    assert register_user().status_code == 201
    response = client.post("/login", json={"email": "user@example.edu", "password": "secure-password"}, headers={"X-CSRFToken": csrf})
    assert response.status_code == 200
    assert client.get("/api/my-items").status_code == 200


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


def test_upload_validation(client, csrf, register_user):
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
    oversized_image = Image.new("RGB", (2001, 1000), "blue")
    oversized_stream = io.BytesIO()
    oversized_image.save(oversized_stream, format="PNG")
    oversized = client.post("/report", data={**fields, "image": (io.BytesIO(oversized_stream.getvalue()), "large.png")}, headers={"X-CSRFToken": csrf}, content_type="multipart/form-data")
    assert oversized.status_code == 400


def test_matching_parameter_and_embedding_validation(app):
    with app.app_context():
        with pytest.raises(ValueError):
            matching_service.find_matches(1, threshold=1.1)
        with pytest.raises(ValueError):
            matching_service.find_matches(1, weights={"name": -1})
        with pytest.raises(ValueError):
            matching_service.find_matches(1, top_k=0)
        assert matching_service.load_embedding(999) is None


def test_matching_only_returns_active_opposite_type(app):
    with app.app_context():
        user = User(name="Match User", email="match@example.edu", password="hash")
        db.session.add(user)
        db.session.commit()
        current = create_item(user.id, "Black phone", "Electronics", "lost", "Black", "Phone", "Library", None, "active")
        eligible = create_item(user.id, "Phone", "Electronics", "found", "Black", "Phone", "Library", None, "active")
        create_item(user.id, "Black phone", "Electronics", "lost", "Black", "Phone", "Library", None, "active")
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
