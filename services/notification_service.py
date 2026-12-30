"""Post-commit account notifications delivered through the shared email service."""

import logging
import re

from flask import current_app

from models import User
from services.email_service import send_email


logger = logging.getLogger(__name__)
EMAIL_PATTERN = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+\Z")


def _valid_recipient(user):
    return bool(
        isinstance(user, User)
        and user.email_verified
        and isinstance(user.email, str)
        and len(user.email) <= 120
        and EMAIL_PATTERN.fullmatch(user.email)
    )


def _send_notification(event, template_name, subject, user, item, *, other_item=None):
    if not _valid_recipient(user) or not item or type(item.id) is not int or not item.item_name:
        logger.info("Notification skipped: event=%s reason=invalid-recipient-or-item", event)
        return False
    if other_item is not None and (type(other_item.id) is not int or not other_item.item_name):
        logger.info("Notification skipped: event=%s reason=invalid-related-item", event)
        return False

    try:
        app_base_url = current_app.config["APP_BASE_URL"].rstrip("/")
        context = {
            "application_name": "Lost & Found",
            "item_name": item.item_name,
            "item_type": (item.type or "").capitalize(),
            "item_status": item.status.capitalize(),
            "item_url": f"{app_base_url}/items/{item.id}",
            "other_item_name": other_item.item_name if other_item is not None else None,
        }
        html_body = current_app.jinja_env.get_template(
            f"emails/notifications/{template_name}.html"
        ).render(**context)
        text_body = current_app.jinja_env.get_template(
            f"emails/notifications/{template_name}.txt"
        ).render(**context)
        delivered = send_email(user.email, subject, html_body, text_message=text_body)
        if not delivered:
            logger.warning("Notification delivery failed: event=%s", event)
        return bool(delivered)
    except Exception as exc:
        # Exception strings can contain addresses, message content, or URL data.
        logger.warning(
            "Notification rendering failed: event=%s exception=%s",
            event,
            type(exc).__name__,
        )
        return False


def send_item_submission_received(user, item):
    return _send_notification(
        "item_submission_received", "item_submission_received", "We received your item report", user, item
    )


def send_item_approved(user, item):
    return _send_notification(
        "item_approved", "item_approved", "Your item report was approved", user, item
    )


def send_item_rejected(user, item):
    return _send_notification(
        "item_rejected", "item_rejected", "Update on your item report", user, item
    )


def send_match_confirmed(user, item, other_item):
    return _send_notification(
        "match_confirmed", "match_confirmed", "A potential match was confirmed", user, item,
        other_item=other_item,
    )


def send_item_resolved(user, item):
    return _send_notification(
        "item_resolved", "item_resolved", "Your item report was marked resolved", user, item
    )
