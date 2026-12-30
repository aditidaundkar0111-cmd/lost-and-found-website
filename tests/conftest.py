import re

import numpy as np
import pytest

from app import create_app
from database import db


@pytest.fixture()
def app(tmp_path, monkeypatch):
    monkeypatch.setattr("services.embedding_service.generate_embedding", lambda item: np.ones(384, dtype=np.float32))
    monkeypatch.setattr("app.send_verification_email", lambda *args, **kwargs: True)
    monkeypatch.setattr("services.notification_service.send_email", lambda *args, **kwargs: True)
    application = create_app({
        "TESTING": True,
        "SECRET_KEY": "test-only-secret-key",
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{(tmp_path / 'test.db').as_posix()}",
        "UPLOAD_FOLDER": str(tmp_path / "uploads"),
        "APP_BASE_URL": "https://test.example.edu",
        "MAX_IMAGE_PIXELS": 2_000_000,
        "SESSION_COOKIE_SECURE": False,
    })
    with application.app_context():
        db.create_all()
    yield application
    with application.app_context():
        db.session.remove()
        db.drop_all()


@pytest.fixture()
def client(app):
    return app.test_client()


def csrf_token(client, path="/"):
    response = client.get(path)
    match = re.search(rb'name="csrf-token" content="([^"]+)"', response.data)
    assert match, f"CSRF token not rendered on {path}"
    return match.group(1).decode()


@pytest.fixture()
def csrf(client):
    return csrf_token(client, "/login")


@pytest.fixture()
def register_user(client, csrf, app):
    def register(email="user@example.edu", name="Campus User", password="secure-password"):
        response = client.post("/register", json={"email": email, "name": name, "password": password}, headers={"X-CSRFToken": csrf})
        if response.status_code == 202:
            from models import User
            with app.app_context():
                user = User.query.filter_by(email=email.strip().lower()).first()
                if user is not None:
                    user.email_verified = True
                    db.session.commit()
        return response
    return register
