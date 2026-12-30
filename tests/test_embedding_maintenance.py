import numpy as np
import pytest
import re
from werkzeug.security import generate_password_hash

from database import db
from models import Item, ItemEmbedding, User
from services import embedding_maintenance_service as maintenance
from services.embedding_service import EMBEDDING_DIMENSION, EMBEDDING_PROFILE, MODEL_NAME


def _vector(value=1.0):
    result = np.zeros(EMBEDDING_DIMENSION, dtype=np.float32)
    result[0] = value
    return result


def _create_items(app, profiles=(), statuses=None):
    statuses = statuses or ["approved"] * len(profiles)
    with app.app_context():
        user = User(name="Maintenance Test", email=f"maint-{id(profiles)}-{id(statuses)}@example.edu", password="hash")
        db.session.add(user)
        db.session.flush()
        items = []
        records = []
        for index, (profile, status) in enumerate(zip(profiles, statuses)):
            item = Item(
                user_id=user.id, item_name=f"Item {index}", category="Test category", type="lost",
                color="Blue", location="North Library", image=f"keep-{index}.jpg", image_hash="0123456789abcdef",
                status=status,
            )
            db.session.add(item)
            db.session.flush()
            items.append(item)
            if profile is not None:
                record = ItemEmbedding(
                    item_id=item.id,
                    embedding=_vector().tobytes() if profile != "invalid" else b"invalid-vector-bytes",
                    model_name=EMBEDDING_PROFILE if profile == "current" else MODEL_NAME if profile == "legacy" else "all-MiniLM-L6-v2:text-v1" if profile == "outdated" else EMBEDDING_PROFILE,
                )
                db.session.add(record)
                records.append(record)
        db.session.commit()
        return [item.id for item in items], [record.id for record in records]


def test_embedding_profile_classification_covers_missing_legacy_outdated_current_and_invalid(app):
    item_ids, record_ids = _create_items(app, [None, "legacy", "outdated", "current", "invalid"])
    with app.app_context():
        records = {record.item_id: record for record in ItemEmbedding.query.filter(ItemEmbedding.item_id.in_(item_ids)).all()}
        actual = [maintenance.classify_embedding_record(records.get(item_id)) for item_id in item_ids]
    assert actual == ["missing", "legacy", "outdated", "current", "invalid"]


def test_regeneration_updates_missing_legacy_and_outdated_records_without_duplicates(app):
    item_ids, old_record_ids = _create_items(app, [None, "legacy", "outdated"])
    with app.app_context():
        progress = maintenance.regenerate_embeddings(embedding_generator=lambda item: _vector())
    assert progress["total_eligible_items"] == 3
    assert progress["missing_records"] == 1
    assert progress["legacy_embeddings"] == 1
    assert progress["outdated_profile_embeddings"] == 1
    assert progress["successfully_regenerated"] == 3
    assert progress["failed_generations"] == 0
    with app.app_context():
        records = ItemEmbedding.query.order_by(ItemEmbedding.item_id).all()
        assert len(records) == 3
        assert [record.item_id for record in records] == item_ids
        assert [record.model_name for record in records] == [EMBEDDING_PROFILE] * 3
        assert [record.id for record in records[1:]] == old_record_ids


def test_failed_regeneration_preserves_existing_embedding(app):
    item_ids, record_ids = _create_items(app, ["legacy"])
    with app.app_context():
        original = db.session.get(ItemEmbedding, record_ids[0])
        original_bytes, original_profile = original.embedding, original.model_name
    def fail(_item):
        raise RuntimeError("generation failed")
    with app.app_context():
        progress = maintenance.regenerate_embeddings(embedding_generator=fail)
    assert progress["failed_generations"] == 1
    assert progress["successfully_regenerated"] == 0
    with app.app_context():
        stored = ItemEmbedding.query.filter_by(item_id=item_ids[0]).one()
        assert stored.id == record_ids[0]
        assert stored.embedding == original_bytes
        assert stored.model_name == original_profile


def test_successful_regeneration_is_retry_safe_and_skips_current_rows(app):
    item_ids, record_ids = _create_items(app, ["legacy"])
    calls = {"count": 0}
    def fail_once(_item):
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("transient failure")
        return _vector(2.0)
    with app.app_context():
        first = maintenance.regenerate_embeddings(embedding_generator=fail_once)
        second = maintenance.regenerate_embeddings(embedding_generator=fail_once)
        third = maintenance.regenerate_embeddings(embedding_generator=fail_once)
    assert first["failed_generations"] == 1
    assert second["successfully_regenerated"] == 1
    assert third["already_current_embeddings"] == 1
    assert calls["count"] == 2
    with app.app_context():
        assert ItemEmbedding.query.filter_by(item_id=item_ids[0]).count() == 1
        assert ItemEmbedding.query.filter_by(item_id=item_ids[0]).one().id == record_ids[0]


def test_empty_database_reports_zero_progress_without_loading_model(app, monkeypatch):
    def unexpected_load():
        raise AssertionError("model should not load for an empty database")
    monkeypatch.setattr("services.embedding_service.get_model", unexpected_load)
    with app.app_context():
        progress = maintenance.regenerate_embeddings()
    assert progress["total_eligible_items"] == 0
    assert progress["processed_items"] == 0
    assert progress["already_current_embeddings"] == 0
    assert progress["successfully_regenerated"] == 0
    assert progress["failed_generations"] == 0
    assert progress["has_more"] is False


def test_model_is_initialized_once_for_a_regeneration_batch(app, monkeypatch):
    _create_items(app, [None, "legacy", "outdated"])
    calls = {"count": 0}
    def get_cached_model():
        calls["count"] += 1
        return object()
    monkeypatch.setattr("services.embedding_service.get_model", get_cached_model)
    monkeypatch.setattr("services.embedding_service.generate_embedding", lambda item: _vector())
    with app.app_context():
        progress = maintenance.regenerate_embeddings()
    assert calls["count"] == 1
    assert progress["successfully_regenerated"] == 3


def test_all_lifecycle_statuses_are_eligible_and_preserved(app):
    statuses = ["pending", "approved", "rejected", "matched", "resolved"]
    item_ids, _ = _create_items(app, [None] * len(statuses), statuses)
    with app.app_context():
        progress = maintenance.regenerate_embeddings(embedding_generator=lambda item: _vector())
    assert progress["total_eligible_items"] == len(statuses)
    assert progress["successfully_regenerated"] == len(statuses)
    with app.app_context():
        stored = [db.session.get(Item, item_id) for item_id in item_ids]
        assert [item.status for item in stored] == statuses
        assert [item.image for item in stored] == [f"keep-{index}.jpg" for index in range(len(statuses))]
        assert [item.image_hash for item in stored] == ["0123456789abcdef"] * len(statuses)


def test_batches_are_ordered_and_return_a_safe_resume_cursor(app):
    item_ids, _ = _create_items(app, [None] * 3)
    with app.app_context():
        first = maintenance.regenerate_embeddings(batch_size=2, embedding_generator=lambda item: _vector())
        second = maintenance.regenerate_embeddings(
            batch_size=2, after_item_id=first["next_after_item_id"], embedding_generator=lambda item: _vector(),
        )
    assert first["processed_items"] == 2
    assert first["has_more"] is True
    assert first["next_after_item_id"] == item_ids[1]
    assert second["processed_items"] == 1
    assert second["has_more"] is False
    assert second["successfully_regenerated"] == 1


@pytest.mark.parametrize("batch_size,after_item_id", [(0, 0), (501, 0), (True, 0), (1, -1), (1, True)])
def test_service_rejects_invalid_batch_parameters(app, batch_size, after_item_id):
    with pytest.raises(ValueError):
        maintenance.regenerate_embeddings(batch_size=batch_size, after_item_id=after_item_id)


def test_regeneration_api_requires_admin_and_validates_parameters(client, csrf, register_user, app, monkeypatch):
    path = "/api/admin/embeddings/regenerate"
    headers = {"X-CSRFToken": csrf}
    anonymous = app.test_client()
    login_page = anonymous.get("/login")
    anonymous_token = re.search(rb'name="csrf-token" content="([^"]+)"', login_page.data).group(1).decode()
    assert anonymous.post(path, json={}, headers={"X-CSRFToken": anonymous_token}).status_code == 401

    assert register_user().status_code == 202
    assert client.post("/login", json={"email": "user@example.edu", "password": "secure-password"}, headers=headers).status_code == 200
    assert client.post(path, json={}, headers=headers).status_code == 403
    client.post("/logout", headers=headers)
    refreshed_login_page = client.get("/login")
    headers["X-CSRFToken"] = re.search(rb'name="csrf-token" content="([^"]+)"', refreshed_login_page.data).group(1).decode()

    with app.app_context():
        admin = User(name="Maintenance Admin", email="maintenance-admin@example.edu", password=generate_password_hash("secure-password"), is_admin=True, email_verified=True)
        db.session.add(admin)
        db.session.flush()
        db.session.add(Item(user_id=admin.id, item_name="Report to maintain", category="Accessories", type="lost", status="pending"))
        db.session.commit()
    assert client.post("/login", json={"email": "maintenance-admin@example.edu", "password": "secure-password"}, headers=headers).status_code == 200
    monkeypatch.setattr("services.embedding_service.get_model", lambda: object())
    monkeypatch.setattr("services.embedding_service.generate_embedding", lambda item: _vector())

    assert client.post(path, json={"batch_size": True}, headers=headers).status_code == 400
    assert client.post(path, json={"private": "not-accepted"}, headers=headers).status_code == 400
    response = client.post(path, json={"batch_size": 1, "after_item_id": 0}, headers=headers)
    assert response.status_code == 200
    assert response.json["success"] is True
    assert "total_eligible_items" in response.json["progress"]
    assert response.json["progress"]["successfully_regenerated"] == 1
    assert "user_email" not in response.json["progress"]
