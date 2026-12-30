import os
import smtplib
import logging
import socket
import ssl
from html import escape
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from dotenv import load_dotenv
from pathlib import Path
from flask import current_app

env_path = Path(__file__).resolve().parent.parent / '.env'
load_dotenv(dotenv_path=env_path, override=False)

EMAIL_ADDRESS = os.getenv('EMAIL_ADDRESS')
EMAIL_PASSWORD = os.getenv('EMAIL_PASSWORD')
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587
logger = logging.getLogger(__name__)


def _safe_smtp_description(exc):
    """Return a fixed, non-sensitive diagnostic category for an SMTP exception."""
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return "Gmail rejected SMTP authentication; verify the account and App Password."
    if isinstance(exc, ssl.SSLError):
        return "TLS negotiation failed."
    if isinstance(exc, socket.gaierror):
        return "DNS resolution for the SMTP server failed."
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "The SMTP operation timed out."
    if isinstance(exc, smtplib.SMTPConnectError):
        return "The SMTP server rejected the connection."
    if isinstance(exc, smtplib.SMTPServerDisconnected):
        return "The SMTP server disconnected unexpectedly."
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return "The SMTP server rejected the recipient."
    if isinstance(exc, smtplib.SMTPSenderRefused):
        return "The SMTP server rejected the configured sender."
    if isinstance(exc, smtplib.SMTPHeloError):
        return "The SMTP server rejected the EHLO greeting."
    if isinstance(exc, smtplib.SMTPDataError):
        return "The SMTP server rejected the message data."
    if isinstance(exc, ValueError):
        return "TLS setup rejected the SSL context or socket state."
    if isinstance(exc, smtplib.SMTPResponseException):
        return "The SMTP server returned an error response."
    if isinstance(exc, OSError):
        return "The SMTP network connection failed."
    return "The SMTP operation failed."


def _safe_smtp_code(exc):
    code = getattr(exc, "smtp_code", None)
    return code if isinstance(code, int) and 100 <= code <= 599 else None


def send_email(to_email, subject, message, *, text_message=None):
    if not EMAIL_ADDRESS or not EMAIL_PASSWORD:
        logger.error(
            "Email delivery unavailable: SMTP configuration incomplete "
            "(email_address_configured=%s, email_password_configured=%s).",
            bool(EMAIL_ADDRESS), bool(EMAIL_PASSWORD),
        )
        return False

    stage = "message construction"
    try:
        msg = MIMEMultipart("alternative") if text_message is not None else MIMEMultipart()
        msg['From'] = EMAIL_ADDRESS
        msg['To'] = to_email
        msg['Subject'] = subject
        if text_message is not None:
            msg.attach(MIMEText(text_message, 'plain', 'utf-8'))
            msg.attach(MIMEText(message, 'html', 'utf-8'))
        else:
            msg.attach(MIMEText(message, 'html'))

        stage = "connection"
        with smtplib.SMTP(host=SMTP_HOST, port=SMTP_PORT, timeout=10) as server:
            stage = "EHLO"
            server.ehlo()
            stage = "SSL context construction"
            tls_context = ssl.create_default_context()
            stage = "STARTTLS negotiation"
            server.starttls(context=tls_context)
            stage = "EHLO after STARTTLS"
            server.ehlo()
            stage = "authentication"
            server.login(EMAIL_ADDRESS, EMAIL_PASSWORD)
            stage = "message sending"
            server.send_message(msg)

        logger.info('Email delivery completed.')
        return True
    except Exception as exc:
        logger.error(
            "Email delivery failed: stage=%s exception=%s smtp_code=%s description=%s",
            stage,
            type(exc).__name__,
            _safe_smtp_code(exc),
            _safe_smtp_description(exc),
        )
        return False


def send_password_reset_email(to_email, reset_url, expiry_minutes=20):
    safe_url = escape(reset_url, quote=True)
    body = (
        '<h2>Reset your password</h2>'
        f'<p>Use this link to choose a new password. It expires in {int(expiry_minutes)} minutes.</p>'
        f'<p><a href="{safe_url}">Reset password</a></p>'
        '<p>If you did not request this, you can ignore this message.</p>'
    )
    return send_email(to_email, 'Reset your Lost & Found password', body)


def send_verification_email(to_email, verification_url, expiry_hours=24):
    """Render and send a verification email through the shared Gmail SMTP path."""
    context = {"verification_url": verification_url, "expiry_hours": int(expiry_hours)}
    html_body = current_app.jinja_env.get_template("emails/verification.html").render(**context)
    text_body = current_app.jinja_env.get_template("emails/verification.txt").render(**context)
    return send_email(
        to_email,
        "Verify your Lost & Found account",
        html_body,
        text_message=text_body,
    )
