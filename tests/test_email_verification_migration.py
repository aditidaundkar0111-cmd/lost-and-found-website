from pathlib import Path
import logging

from flask_migrate import upgrade
import pytest
from sqlalchemy import inspect, text

from app import create_app
from database import db


@pytest.fixture(autouse=True)
def restore_application_logger_state():
    logger = logging.getLogger("services.email_service")
    was_disabled = logger.disabled
    yield
    logger.disabled = was_disabled


def test_email_verification_migration_preserves_existing_sqlite_data(tmp_path):
    database_path = tmp_path / "email-verification-migration.db"
    app = create_app({
        "TESTING": True,
        "SECRET_KEY": "migration-test-secret",
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{database_path.as_posix()}",
        "UPLOAD_FOLDER": str(tmp_path / "uploads"),
        "SESSION_COOKIE_SECURE": False,
    })
    migrations_dir = Path(__file__).resolve().parents[1] / "migrations"

    with app.app_context():
        upgrade(directory=str(migrations_dir), revision="e5a7c9d31f42")
        db.session.execute(text(
            "INSERT INTO users (name, email, password, is_admin, created_at) "
            "VALUES ('Legacy User', 'legacy@example.edu', 'old-hash', 1, CURRENT_TIMESTAMP)"
        ))
        user_id = db.session.execute(text("SELECT id FROM users WHERE email = 'legacy@example.edu'")).scalar_one()
        db.session.execute(text(
            "INSERT INTO items (user_id, item_name, category, type, status) "
            "VALUES (:user_id, 'Legacy backpack', 'Bags', 'lost', 'approved')"
        ), {"user_id": user_id})
        db.session.execute(text(
            "INSERT INTO password_reset_tokens "
            "(user_id, token_hash, created_at, expires_at, used_at, invalidated_at) "
            "VALUES (:user_id, :token_hash, CURRENT_TIMESTAMP, :expires_at, NULL, NULL)"
        ), {"user_id": user_id, "token_hash": "a" * 64, "expires_at": "2099-01-01 00:00:00"})
        db.session.commit()

        upgrade(directory=str(migrations_dir), revision="head")
        db.session.expire_all()

        assert "email_verified" in {column["name"] for column in inspect(db.engine).get_columns("users")}
        user = db.session.execute(text(
            "SELECT email_verified FROM users WHERE id = :user_id"
        ), {"user_id": user_id}).scalar_one()
        assert user in (1, True)
        assert db.session.execute(text("SELECT count(*) FROM items WHERE user_id = :user_id"), {"user_id": user_id}).scalar_one() == 1
        reset_token = db.session.execute(text(
            "SELECT token_hash FROM password_reset_tokens WHERE user_id = :user_id"
        ), {"user_id": user_id}).scalar_one()
        assert reset_token == "a" * 64
        assert "email_verification_tokens" in inspect(db.engine).get_table_names()
        assert db.session.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "f42bd67e901a"
