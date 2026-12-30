import pytest

from config import Config


def clear_database_settings(monkeypatch):
    for key in ("DB_USER", "DB_PASSWORD", "DB_HOST", "DB_PORT", "DB_NAME", "DATABASE_URL"):
        monkeypatch.delenv(key, raising=False)


def test_default_database_is_sqlite(monkeypatch):
    clear_database_settings(monkeypatch)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("FLASK_ENV", raising=False)
    monkeypatch.delenv("FLASK_DEBUG", raising=False)
    assert Config.from_environment().SQLALCHEMY_DATABASE_URI.startswith("sqlite:///")


def test_mysql_credentials_are_parsed_safely(monkeypatch):
    monkeypatch.setenv("DB_USER", "campus user")
    monkeypatch.setenv("DB_PASSWORD", "p@ss:/word")
    monkeypatch.setenv("DB_HOST", "localhost")
    monkeypatch.setenv("DB_PORT", "3306")
    monkeypatch.setenv("DB_NAME", "campus")
    uri = Config.from_environment().SQLALCHEMY_DATABASE_URI
    assert uri.password == "p@ss:/word"
    assert uri.username == "campus user"


def test_production_requires_secret(monkeypatch):
    clear_database_settings(monkeypatch)
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.setenv("APP_BASE_URL", "https://campus.example.edu")
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        Config.from_environment()


def test_production_enforces_secure_session_cookie(monkeypatch):
    clear_database_settings(monkeypatch)
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("SECRET_KEY", "x" * 48)
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "false")
    monkeypatch.setenv("APP_BASE_URL", "https://campus.example.edu")
    assert Config.from_environment().SESSION_COOKIE_SECURE is True


def test_production_rejects_non_https_application_base_url(monkeypatch):
    clear_database_settings(monkeypatch)
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("SECRET_KEY", "x" * 48)
    monkeypatch.setenv("APP_BASE_URL", "http://campus.example.edu")
    with pytest.raises(RuntimeError, match="APP_BASE_URL"):
        Config.from_environment()
