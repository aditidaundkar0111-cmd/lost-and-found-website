"""Check Gmail SMTP stages without sending mail or exposing credentials."""

import smtplib
import ssl
import sys
import platform
import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from services import email_service
from dotenv import dotenv_values

SMTP_SSL_PORT = 465


def _safe_code(exc):
    code = getattr(exc, "smtp_code", None)
    return code if isinstance(code, int) and 100 <= code <= 599 else "none"


SAFE_AUTH_METHODS = {"CRAM-MD5", "PLAIN", "LOGIN", "XOAUTH2", "OAUTHBEARER"}
PYTHON_LOGIN_PREFERENCE = ("CRAM-MD5", "PLAIN", "LOGIN")


def _credential_sources():
    """Compare loaded settings with process environment and .env without printing values."""
    values = dotenv_values(PROJECT_ROOT / ".env")
    results = {}
    for key, loaded in (("EMAIL_ADDRESS", email_service.EMAIL_ADDRESS), ("EMAIL_PASSWORD", email_service.EMAIL_PASSWORD)):
        process_value = os.environ.get(key)
        file_value = values.get(key)
        results[key] = {
            "loaded": bool(loaded),
            "process_present": bool(process_value),
            "file_present": bool(file_value),
            "loaded_matches_process": loaded == process_value if process_value is not None else None,
            "loaded_matches_file": loaded == file_value if file_value is not None else None,
            "process_matches_file": process_value == file_value if process_value is not None and file_value is not None else None,
        }
    return results


def _print_credential_sources():
    sources = _credential_sources()
    for key, state in sources.items():
        print(
            f"{key}: loaded={state['loaded']}, process_environment={state['process_present']}, "
            f".env={state['file_present']}, loaded_matches_process={state['loaded_matches_process']}, "
            f"loaded_matches_.env={state['loaded_matches_file']}, "
            f"process_matches_.env={state['process_matches_file']}"
        )
    matches_file = all(state["loaded_matches_file"] is True for state in sources.values())
    return sources, matches_file


def _print_advertised_auth(server, label):
    advertised = server.esmtp_features.get("auth", "").upper().split()
    methods = [method for method in advertised if method in SAFE_AUTH_METHODS]
    print(f"{label} advertised AUTH methods:", ",".join(methods) if methods else "none")
    first_eligible = next((method for method in PYTHON_LOGIN_PREFERENCE if method in methods), None)
    print(f"{label} smtplib.login first eligible method:", first_eligible or "none")
    return methods


def _login_with_mechanism_diagnostics(server, label):
    attempted = []
    original_auth = server.auth

    def observe_auth(mechanism, authobject, *args, **kwargs):
        if mechanism in SAFE_AUTH_METHODS:
            attempted.append(mechanism)
        return original_auth(mechanism, authobject, *args, **kwargs)

    server.auth = observe_auth
    try:
        server.login(email_service.EMAIL_ADDRESS, email_service.EMAIL_PASSWORD)
    finally:
        print(f"{label} AUTH mechanisms attempted:", ",".join(attempted) if attempted else "none")


def _run_starttls_test(allow_auth):
    server = None
    stage = "TCP connection"
    try:
        # Supplying the hostname in the constructor is required: SMTP.starttls()
        # uses the instance's stored _host for SSLContext.wrap_socket(server_hostname=...).
        server = smtplib.SMTP(
            host=email_service.SMTP_HOST,
            port=email_service.SMTP_PORT,
            timeout=10,
        )
        print("TCP connection: passed")
        print("Socket already TLS wrapped:", isinstance(getattr(server, "sock", None), ssl.SSLSocket))

        stage = "EHLO"
        code, _ = server.ehlo()
        if not 200 <= code < 300:
            raise smtplib.SMTPHeloError(code, b"EHLO rejected")
        print("EHLO: passed")
        print("STARTTLS advertised:", server.has_extn("starttls"))

        stage = "SSL context construction"
        context = ssl.create_default_context()
        print("SSL context check_hostname:", context.check_hostname)
        print("SSL context verify_mode:", context.verify_mode.name)
        stage = "STARTTLS negotiation"
        server.starttls(context=context)
        print("STARTTLS: passed")
        print("Socket TLS wrapped after STARTTLS:", isinstance(getattr(server, "sock", None), ssl.SSLSocket))

        stage = "EHLO after STARTTLS"
        code, _ = server.ehlo()
        if not 200 <= code < 300:
            raise smtplib.SMTPHeloError(code, b"EHLO rejected")
        print("EHLO after STARTTLS: passed")
        _print_advertised_auth(server, "Port 587")

        stage = "authentication"
        if not allow_auth:
            print("Port 587 authentication skipped: loaded credentials do not match .env.")
            return 1
        _login_with_mechanism_diagnostics(server, "Port 587")
        print("Port 587 authentication: passed")
        return 0
    except Exception as exc:
        print("Port 587", stage, "exception class:", type(exc).__name__)
        print("Port 587", stage, "SMTP response code:", _safe_code(exc))
        return 1
    finally:
        if server is not None:
            try:
                server.quit()
            except Exception:
                server.close()


def _run_ssl_test(allow_auth):
    server = None
    stage = "SSL context construction"
    try:
        context = ssl.create_default_context()
        stage = "TCP/TLS connection"
        # SMTP_SSL performs the TLS handshake during construction.
        server = smtplib.SMTP_SSL(
            host=email_service.SMTP_HOST,
            port=SMTP_SSL_PORT,
            context=context,
            timeout=10,
        )
        print("Port 465 TCP connection and TLS: passed")
        stage = "EHLO after TLS"
        code, _ = server.ehlo()
        if not 200 <= code < 300:
            raise smtplib.SMTPHeloError(code, b"EHLO rejected")
        _print_advertised_auth(server, "Port 465")
        stage = "authentication"
        if not allow_auth:
            print("Port 465 authentication skipped: loaded credentials do not match .env.")
            return 1
        _login_with_mechanism_diagnostics(server, "Port 465")
        print("Port 465 authentication: passed")
        return 0
    except Exception as exc:
        print("Port 465", stage, "exception class:", type(exc).__name__)
        print("Port 465", stage, "SMTP response code:", _safe_code(exc))
        return 1
    finally:
        if server is not None:
            try:
                server.quit()
            except Exception:
                server.close()


def run_diagnostic():
    print("Python:", platform.python_version())
    print("OpenSSL:", ssl.OPENSSL_VERSION)
    sources, credentials_match_file = _print_credential_sources()
    credentials_loaded = all(state["loaded"] for state in sources.values())
    if not credentials_loaded:
        print("SMTP configuration exception class: RuntimeError")
        print("SMTP configuration response code: none")
        return 1
    if not credentials_match_file:
        print("Authentication skipped: loaded settings differ from the current .env file.")

    starttls_result = _run_starttls_test(credentials_match_file)
    ssl_result = _run_ssl_test(credentials_match_file)
    print("No email was sent.")
    return 0 if starttls_result == 0 and ssl_result == 0 else 1


if __name__ == "__main__":
    raise SystemExit(run_diagnostic())
