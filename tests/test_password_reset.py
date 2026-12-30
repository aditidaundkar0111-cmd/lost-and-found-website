from datetime import timedelta
import logging
import smtplib
import ssl
import socket
from urllib.parse import urlparse

import pytest
from sqlalchemy.dialects import mysql, sqlite
from sqlalchemy.schema import CreateTable
from werkzeug.security import check_password_hash, generate_password_hash

from database import db
from models import PasswordResetToken, User
from services import email_service
from services.password_reset_service import create_reset_token, token_digest, utc_now_naive
from tools import smtp_diagnostic


def _add_user(app, email="reset-user@example.edu", password="original-password"):
    with app.app_context():
        user = User(name="Reset User", email=email, password=generate_password_hash(password), email_verified=True)
        db.session.add(user)
        db.session.commit()
        return user.id


def _reset_token_from_url(url):
    return urlparse(url).fragment


def _submit_token(client, csrf, token, password="new-secure-password", confirmation="new-secure-password"):
    return client.post(
        "/reset-password",
        data={"token": token, "password": password, "confirm_password": confirmation},
        headers={"X-CSRFToken": csrf},
    )


def _request_reset(client, csrf, email):
    return client.post(
        "/forgot-password",
        data={"email": email},
        headers={"X-CSRFToken": csrf},
    )


def test_forgot_password_page_and_login_link(client):
    response = client.get("/forgot-password")
    assert response.status_code == 200
    assert b"Enter the email address associated with your account" in response.data
    login = client.get("/login")
    assert b'href="/forgot-password"' in login.data


def test_registered_and_unknown_email_have_same_generic_response(client, csrf, app, monkeypatch):
    _add_user(app)
    delivered = []
    monkeypatch.setattr("app.send_password_reset_email", lambda address, url, expiry_minutes: delivered.append((address, url, expiry_minutes)) or True)

    registered = _request_reset(client, csrf, "reset-user@example.edu")
    unknown = _request_reset(client, csrf, "missing-user@example.edu")

    assert registered.status_code == unknown.status_code == 200
    assert registered.data == unknown.data
    assert len(delivered) == 1
    assert delivered[0][0] == "reset-user@example.edu"
    assert delivered[0][2] == 20
    assert registered.headers["Cache-Control"] == "no-store"
    assert registered.headers["Referrer-Policy"] == "no-referrer"


def test_reset_tokens_are_hashed_expire_and_replace_previous(client, csrf, app, monkeypatch):
    _add_user(app)
    urls = []
    monkeypatch.setattr("app.send_password_reset_email", lambda address, url, expiry_minutes: urls.append(url) or True)

    first = _request_reset(client, csrf, "reset-user@example.edu")
    second = _request_reset(client, csrf, "reset-user@example.edu")
    first_token, second_token = map(_reset_token_from_url, urls)
    assert first.status_code == second.status_code == 200
    assert first_token != second_token
    assert first_token not in urls[0].split("#", 1)[0]
    assert _submit_token(client, csrf, first_token).status_code == 400
    assert client.get("/reset-password").status_code == 200

    with app.app_context():
        records = PasswordResetToken.query.order_by(PasswordResetToken.id).all()
        assert len(records) == 2
        assert records[0].token_hash == token_digest(first_token)
        assert records[1].token_hash == token_digest(second_token)
        assert all(record.token_hash not in {first_token, second_token} for record in records)
        assert records[0].invalidated_at is not None
        assert records[1].invalidated_at is None
        lifetime = records[1].expires_at - records[1].created_at
        assert lifetime == timedelta(minutes=20)


def test_invalid_and_expired_tokens_are_rejected(client, csrf, app):
    assert client.get("/reset-password").status_code == 200
    user_id = _add_user(app)
    with app.app_context():
        now = utc_now_naive()
        db.session.add(PasswordResetToken(
            user_id=user_id,
            token_hash=token_digest("expired-token"),
            created_at=now - timedelta(minutes=21),
            expires_at=now - timedelta(minutes=1),
        ))
        db.session.commit()
    response = _submit_token(client, csrf, "expired-token")
    assert response.status_code == 400
    assert b"invalid, expired, or already used" in response.data


def test_successful_reset_changes_password_consumes_token_and_invalidates_others(client, csrf, app, monkeypatch):
    user_id = _add_user(app)
    urls = []
    monkeypatch.setattr("app.send_password_reset_email", lambda address, url, expiry_minutes: urls.append(url) or True)
    _request_reset(client, csrf, "reset-user@example.edu")
    first_token = _reset_token_from_url(urls[-1])
    _request_reset(client, csrf, "reset-user@example.edu")
    active_token = _reset_token_from_url(urls[-1])

    response = _submit_token(client, csrf, active_token)
    assert response.status_code == 200
    assert b"Password reset successful" in response.data
    assert b"Continue to login" in response.data

    with app.app_context():
        user = db.session.get(User, user_id)
        assert check_password_hash(user.password, "new-secure-password")
        assert not check_password_hash(user.password, "original-password")
        records = PasswordResetToken.query.filter_by(user_id=user_id).all()
        active = next(record for record in records if record.token_hash == token_digest(active_token))
        previous = next(record for record in records if record.token_hash == token_digest(first_token))
        assert active.used_at is not None
        assert previous.invalidated_at is not None

    with client.session_transaction() as session:
        assert "user_email" not in session
    reused = _submit_token(client, csrf, active_token)
    assert reused.status_code == 400
    login_old = client.post("/login", json={"email": "reset-user@example.edu", "password": "original-password"}, headers={"X-CSRFToken": csrf})
    login_new = client.post("/login", json={"email": "reset-user@example.edu", "password": "new-secure-password"}, headers={"X-CSRFToken": csrf})
    assert login_old.status_code == 401
    assert login_new.status_code == 200


def test_bad_confirmation_does_not_consume_token(client, csrf, app, monkeypatch):
    _add_user(app)
    urls = []
    monkeypatch.setattr("app.send_password_reset_email", lambda address, url, expiry_minutes: urls.append(url) or True)
    _request_reset(client, csrf, "reset-user@example.edu")
    token = _reset_token_from_url(urls[-1])
    response = _submit_token(client, csrf, token, confirmation="different-password")
    assert response.status_code == 400
    assert b"passwords do not match" in response.data
    assert client.get("/reset-password").status_code == 200


def test_forgot_and_reset_require_csrf(client, app, monkeypatch):
    _add_user(app)
    monkeypatch.setattr("app.send_password_reset_email", lambda *args, **kwargs: True)
    assert client.post("/forgot-password", data={"email": "reset-user@example.edu"}).status_code == 400
    response = client.post("/forgot-password", data={"email": "reset-user@example.edu"}, headers={"X-CSRFToken": "invalid"})
    assert response.status_code == 400
    assert client.post("/reset-password", data={"token": "invalid-token", "password": "new-secure-password"}).status_code == 400


def test_smtp_failure_keeps_generic_response_and_invalidates_token(client, csrf, app, monkeypatch):
    user_id = _add_user(app)
    monkeypatch.setattr("app.send_password_reset_email", lambda *args, **kwargs: False)
    response = _request_reset(client, csrf, "reset-user@example.edu")
    assert response.status_code == 200
    assert b"email delivery is available" in response.data
    with app.app_context():
        token = PasswordResetToken.query.filter_by(user_id=user_id).one()
        assert token.invalidated_at is not None


def test_forgot_password_rate_limit(client, csrf, app, monkeypatch):
    app.config["PASSWORD_RESET_RATE_LIMIT"] = 2
    monkeypatch.setattr("app.send_password_reset_email", lambda *args, **kwargs: True)
    assert _request_reset(client, csrf, "one@example.edu").status_code == 200
    assert _request_reset(client, csrf, "two@example.edu").status_code == 200
    limited = _request_reset(client, csrf, "three@example.edu")
    assert limited.status_code == 429
    assert b"Too many password reset requests" in limited.data


def test_email_helper_uses_gmail_starttls_and_contains_reset_url(monkeypatch):
    sent = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            sent["connection"] = (host, port, timeout)

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return False

        def ehlo(self):
            sent["ehlo"] = sent.get("ehlo", 0) + 1

        def starttls(self, context):
            sent["starttls"] = context

        def login(self, username, password):
            sent["login"] = (username, password)

        def send_message(self, message):
            sent["message"] = message

    monkeypatch.setattr(email_service, "EMAIL_ADDRESS", "sender@example.edu")
    monkeypatch.setattr(email_service, "EMAIL_PASSWORD", "test-only-app-password")
    monkeypatch.setattr(email_service.smtplib, "SMTP", FakeSMTP)

    result = email_service.send_password_reset_email(
        "user@example.edu", "https://campus.example/reset-password/test-token"
    )
    assert result is True
    assert sent["connection"] == (email_service.SMTP_HOST, email_service.SMTP_PORT, 10)
    assert sent["starttls"].check_hostname is True
    assert sent["starttls"].verify_mode == ssl.CERT_REQUIRED
    assert sent["login"] == ("sender@example.edu", "test-only-app-password")
    assert "https://campus.example/reset-password/test-token" in sent["message"].as_string()


def test_smtp_failure_returns_false_without_raising(monkeypatch):
    class BrokenSMTP:
        def __init__(self, *args, **kwargs):
            raise OSError("simulated SMTP outage")

    monkeypatch.setattr(email_service, "EMAIL_ADDRESS", "sender@example.edu")
    monkeypatch.setattr(email_service, "EMAIL_PASSWORD", "test-only-app-password")
    monkeypatch.setattr(email_service.smtplib, "SMTP", BrokenSMTP)
    assert email_service.send_email("user@example.edu", "Subject", "Body") is False


def test_smtp_authentication_failure_logs_only_safe_diagnostics(monkeypatch, caplog):
    class AuthFailureSMTP:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return False

        def ehlo(self):
            return None

        def starttls(self, context):
            return None

        def login(self, username, password):
            raise smtplib.SMTPAuthenticationError(535, b"auth denied for private-user@example.com")

    monkeypatch.setattr(email_service, "EMAIL_ADDRESS", "private-user@example.com")
    monkeypatch.setattr(email_service, "EMAIL_PASSWORD", "private-app-password")
    monkeypatch.setattr(email_service.smtplib, "SMTP", AuthFailureSMTP)
    caplog.set_level(logging.ERROR, logger=email_service.__name__)

    assert email_service.send_email("recipient@example.com", "Subject", "Body") is False
    logged = caplog.text
    assert "stage=authentication" in logged
    assert "exception=SMTPAuthenticationError" in logged
    assert "smtp_code=535" in logged
    assert "Gmail rejected SMTP authentication" in logged
    assert "private-user@example.com" not in logged
    assert "private-app-password" not in logged
    assert "auth denied" not in logged


def test_smtp_dns_failure_logs_safe_connection_diagnosis(monkeypatch, caplog):
    def fail_dns(*args, **kwargs):
        raise socket.gaierror(socket.EAI_AGAIN, "smtp.gmail.com private detail")

    monkeypatch.setattr(email_service, "EMAIL_ADDRESS", "private-user@example.com")
    monkeypatch.setattr(email_service, "EMAIL_PASSWORD", "private-app-password")
    monkeypatch.setattr(email_service.smtplib, "SMTP", fail_dns)
    caplog.set_level(logging.ERROR, logger=email_service.__name__)

    assert email_service.send_email("recipient@example.com", "Subject", "Body") is False
    logged = caplog.text
    assert "stage=connection" in logged
    assert "exception=gaierror" in logged
    assert "DNS resolution for the SMTP server failed" in logged
    assert "private-user@example.com" not in logged
    assert "private-app-password" not in logged
    assert "private detail" not in logged


def test_smtp_diagnostic_checks_stages_without_sending_or_printing_secrets(monkeypatch, capsys):
    stages = []
    ssl_stages = []
    monkeypatch.setattr(smtp_diagnostic, "_credential_sources", lambda: ({
        key: {"loaded": True, "process_present": True, "file_present": True,
              "loaded_matches_process": True, "loaded_matches_file": True, "process_matches_file": True}
        for key in ("EMAIL_ADDRESS", "EMAIL_PASSWORD")
    }))

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            stages.append(("init", host, port, timeout))
            self.sock = None
            self.esmtp_features = {}

        def ehlo(self):
            stages.append(("ehlo",))
            self.esmtp_features = {"auth": "PLAIN LOGIN XOAUTH2"}
            return 250, b"safe test response"

        def has_extn(self, name):
            return name == "starttls"

        def starttls(self, context):
            stages.append(("starttls",))

        def login(self, username, password):
            stages.append(("login",))
            return self.auth("PLAIN", None)

        def auth(self, mechanism, authobject, initial_response_ok=True):
            stages.append(("auth", mechanism))
            return 235, b"authenticated"

        def quit(self):
            stages.append(("quit",))

    class FakeSMTPSSL:
        def __init__(self, host, port, context, timeout):
            ssl_stages.append(("init", host, port, context.check_hostname, context.verify_mode, timeout))
            self.esmtp_features = {}

        def ehlo(self):
            self.esmtp_features = {"auth": "PLAIN LOGIN XOAUTH2"}
            return 250, b"safe test response"

        def login(self, username, password):
            ssl_stages.append(("login",))
            return self.auth("PLAIN", None)

        def auth(self, mechanism, authobject, initial_response_ok=True):
            ssl_stages.append(("auth", mechanism))
            return 235, b"authenticated"

        def quit(self):
            ssl_stages.append(("quit",))

    monkeypatch.setattr(email_service, "EMAIL_ADDRESS", "private-user@example.com")
    monkeypatch.setattr(email_service, "EMAIL_PASSWORD", "private-app-password")
    monkeypatch.setattr(smtp_diagnostic.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtp_diagnostic.smtplib, "SMTP_SSL", FakeSMTPSSL)

    assert smtp_diagnostic.run_diagnostic() == 0
    output = capsys.readouterr().out
    assert "TCP connection: passed" in output
    assert "Socket already TLS wrapped: False" in output
    assert "STARTTLS advertised: True" in output
    assert "STARTTLS: passed" in output
    assert "EHLO after STARTTLS: passed" in output
    assert "Port 587 authentication: passed" in output
    assert "Port 465 TCP connection and TLS: passed" in output
    assert "Port 465 authentication: passed" in output
    assert "Port 587 smtplib.login first eligible method: PLAIN" in output
    assert "Port 587 AUTH mechanisms attempted: PLAIN" in output
    assert "No email was sent." in output
    assert "private-user@example.com" not in output
    assert "private-app-password" not in output
    assert [stage[0] for stage in stages] == ["init", "ehlo", "starttls", "ehlo", "login", "auth", "quit"]
    assert stages[0][1:3] == (email_service.SMTP_HOST, email_service.SMTP_PORT)
    assert ssl_stages[0] == ("init", "smtp.gmail.com", 465, True, ssl.CERT_REQUIRED, 10)
    assert [stage[0] for stage in ssl_stages] == ["init", "login", "auth", "quit"]


def test_smtp_diagnostic_auth_failure_prints_only_class_and_response_code(monkeypatch, capsys):
    monkeypatch.setattr(smtp_diagnostic, "_credential_sources", lambda: ({
        key: {"loaded": True, "process_present": True, "file_present": True,
              "loaded_matches_process": True, "loaded_matches_file": True, "process_matches_file": True}
        for key in ("EMAIL_ADDRESS", "EMAIL_PASSWORD")
    }))

    class FakeSMTPSSL:
        def __init__(self, host, port, context, timeout):
            self.esmtp_features = {}

        def ehlo(self):
            self.esmtp_features = {"auth": "PLAIN LOGIN XOAUTH2"}
            return 250, b"safe test response"

        def login(self, username, password):
            return self.auth("PLAIN", None)

        def auth(self, mechanism, authobject, initial_response_ok=True):
            return 235, b"authenticated"

        def quit(self):
            pass

    class AuthFailureSMTP:
        def __init__(self, host, port, timeout):
            self.sock = None
            self.esmtp_features = {}

        def ehlo(self):
            self.esmtp_features = {"auth": "PLAIN LOGIN XOAUTH2"}
            return 250, b"safe test response"

        def has_extn(self, name):
            return name == "starttls"

        def starttls(self, context):
            pass

        def login(self, username, password):
            return self.auth("PLAIN", None)

        def auth(self, mechanism, authobject, initial_response_ok=True):
            raise smtplib.SMTPAuthenticationError(535, b"private response text")

        def quit(self):
            pass

    monkeypatch.setattr(email_service, "EMAIL_ADDRESS", "private-user@example.com")
    monkeypatch.setattr(email_service, "EMAIL_PASSWORD", "private-app-password")
    monkeypatch.setattr(smtp_diagnostic.smtplib, "SMTP", AuthFailureSMTP)
    monkeypatch.setattr(smtp_diagnostic.smtplib, "SMTP_SSL", FakeSMTPSSL)

    assert smtp_diagnostic.run_diagnostic() == 1
    output = capsys.readouterr().out
    assert "Port 587 authentication exception class: SMTPAuthenticationError" in output
    assert "Port 587 authentication SMTP response code: 535" in output
    assert "Port 587 AUTH mechanisms attempted: PLAIN" in output
    assert "Port 465 authentication: passed" in output
    assert "private-user@example.com" not in output
    assert "private-app-password" not in output
    assert "private response text" not in output


def test_smtp_diagnostic_sanitizes_starttls_value_error(monkeypatch, capsys):
    private_email = "private-user@example.com"
    private_password = "private-app-password"
    private_token = "0123456789abcdef0123456789abcdef"
    monkeypatch.setattr(smtp_diagnostic, "_credential_sources", lambda: ({
        key: {"loaded": True, "process_present": True, "file_present": True,
              "loaded_matches_process": True, "loaded_matches_file": True, "process_matches_file": True}
        for key in ("EMAIL_ADDRESS", "EMAIL_PASSWORD")
    }))

    class FakeSMTPSSL:
        def __init__(self, host, port, context, timeout):
            self.esmtp_features = {}

        def ehlo(self):
            self.esmtp_features = {"auth": "PLAIN LOGIN XOAUTH2"}
            return 250, b"safe test response"

        def login(self, username, password):
            pass

        def quit(self):
            pass

    class ValueErrorSMTP:
        def __init__(self, host, port, timeout):
            self.sock = None
            self.esmtp_features = {}

        def ehlo(self):
            self.esmtp_features = {"auth": "PLAIN LOGIN XOAUTH2"}
            return 250, b"safe test response"

        def has_extn(self, name):
            return name == "starttls"

        def starttls(self, context):
            raise ValueError(f"bad {private_email} {private_password} https://example.test/{private_token}")

        def quit(self):
            pass

    monkeypatch.setattr(email_service, "EMAIL_ADDRESS", private_email)
    monkeypatch.setattr(email_service, "EMAIL_PASSWORD", private_password)
    monkeypatch.setattr(smtp_diagnostic.smtplib, "SMTP", ValueErrorSMTP)
    monkeypatch.setattr(smtp_diagnostic.smtplib, "SMTP_SSL", FakeSMTPSSL)

    assert smtp_diagnostic.run_diagnostic() == 1
    output = capsys.readouterr().out
    assert "Port 587 STARTTLS negotiation exception class: ValueError" in output
    assert "Port 587 STARTTLS negotiation SMTP response code: none" in output
    assert private_email not in output
    assert private_password not in output
    assert private_token not in output
    assert "https://example.test" not in output


def test_credential_source_check_detects_process_environment_overriding_env_file(monkeypatch):
    monkeypatch.setenv("EMAIL_ADDRESS", "process-only-address@example.test")
    monkeypatch.setenv("EMAIL_PASSWORD", "process-only-password")
    monkeypatch.setattr(email_service, "EMAIL_ADDRESS", "loaded-process-address@example.test")
    monkeypatch.setattr(email_service, "EMAIL_PASSWORD", "loaded-process-password")
    monkeypatch.setattr(smtp_diagnostic, "dotenv_values", lambda path: {
        "EMAIL_ADDRESS": "new-env-file-address@example.test",
        "EMAIL_PASSWORD": "new-env-file-password",
    })

    sources = smtp_diagnostic._credential_sources()
    matches_file = all(state["loaded_matches_file"] is True for state in sources.values())

    assert matches_file is False
    assert sources["EMAIL_ADDRESS"]["loaded_matches_process"] is False
    assert sources["EMAIL_ADDRESS"]["loaded_matches_file"] is False
    assert sources["EMAIL_PASSWORD"]["loaded_matches_process"] is False
    assert sources["EMAIL_PASSWORD"]["loaded_matches_file"] is False


def test_smtplib_starttls_receives_constructor_hostname_and_keeps_verification(monkeypatch):
    received = {}

    def fake_connect(smtp, host, port):
        smtp.sock = object()
        received["connection"] = (host, port)
        return 220, b"connected"

    class RecordingContext:
        check_hostname = True
        verify_mode = ssl.CERT_REQUIRED

        def wrap_socket(self, sock, server_hostname):
            received["server_hostname"] = server_hostname
            received["context_check_hostname"] = self.check_hostname
            received["context_verify_mode"] = self.verify_mode
            return object()

    monkeypatch.setattr(smtplib.SMTP, "connect", fake_connect)
    smtp = smtplib.SMTP(host=email_service.SMTP_HOST, port=email_service.SMTP_PORT)
    smtp.helo_resp = (250, b"EHLO complete")
    smtp.esmtp_features = {"starttls": ""}
    smtp.docmd = lambda command: (220, b"ready for TLS")

    smtp.starttls(context=RecordingContext())

    assert received["connection"] == ("smtp.gmail.com", 587)
    assert received["server_hostname"] == "smtp.gmail.com"
    assert received["context_check_hostname"] is True
    assert received["context_verify_mode"] == ssl.CERT_REQUIRED


def test_password_reset_table_compiles_for_sqlite_and_mysql():
    sqlite_sql = str(CreateTable(PasswordResetToken.__table__).compile(dialect=sqlite.dialect()))
    mysql_sql = str(CreateTable(PasswordResetToken.__table__).compile(dialect=mysql.dialect()))
    assert "password_reset_tokens" in sqlite_sql
    assert "password_reset_tokens" in mysql_sql
    assert "FOREIGN KEY(user_id) REFERENCES users (id)" in sqlite_sql
    assert "FOREIGN KEY(user_id) REFERENCES users (id)" in mysql_sql
