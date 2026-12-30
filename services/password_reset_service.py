"""Password reset token operations and process-local request throttling."""

import hashlib
import hmac
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

from werkzeug.security import generate_password_hash

from database import db
from models import PasswordResetToken, User


def utc_now_naive():
    """Return UTC as a naive value, matching the project's DateTime columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def token_digest(raw_token):
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def create_reset_token(user_id, ttl_minutes=20):
    raw_token = secrets.token_urlsafe(32)
    digest = token_digest(raw_token)
    now = utc_now_naive()
    PasswordResetToken.query.filter_by(
        user_id=user_id, used_at=None, invalidated_at=None
    ).update({"invalidated_at": now}, synchronize_session=False)
    record = PasswordResetToken(
        user_id=user_id,
        token_hash=digest,
        created_at=now,
        expires_at=now + timedelta(minutes=ttl_minutes),
    )
    db.session.add(record)
    db.session.commit()
    return raw_token, record


def get_valid_reset_token(raw_token, *, lock=False):
    if not isinstance(raw_token, str) or not raw_token or len(raw_token) > 200:
        return None
    digest = token_digest(raw_token)
    query = PasswordResetToken.query.filter_by(token_hash=digest)
    if lock:
        query = query.with_for_update()
    record = query.first()
    if record is None or not hmac.compare_digest(record.token_hash, digest):
        return None
    now = utc_now_naive()
    if record.used_at is not None or record.invalidated_at is not None or record.expires_at <= now:
        return None
    return record


def reset_user_password(raw_token, new_password):
    """Atomically consume a valid token, update its user's password and revoke siblings."""
    record = get_valid_reset_token(raw_token, lock=True)
    if record is None:
        return False
    user = db.session.get(User, record.user_id)
    if user is None:
        return False
    now = utc_now_naive()
    user.password = generate_password_hash(new_password)
    record.used_at = now
    PasswordResetToken.query.filter(
        PasswordResetToken.user_id == record.user_id,
        PasswordResetToken.id != record.id,
        PasswordResetToken.used_at.is_(None),
        PasswordResetToken.invalidated_at.is_(None),
    ).update({"invalidated_at": now}, synchronize_session=False)
    db.session.commit()
    return True


class RequestThrottle:
    """Small fixed-window throttle for a single application process."""

    def __init__(self):
        self._lock = threading.Lock()
        self._buckets = {}

    def allow(self, key, limit, window_seconds):
        now = time.monotonic()
        normalized_key = key or "unknown"
        with self._lock:
            expired = [bucket_key for bucket_key, (_, reset_at) in self._buckets.items() if reset_at <= now]
            for bucket_key in expired:
                self._buckets.pop(bucket_key, None)
            count, reset_at = self._buckets.get(normalized_key, (0, now + window_seconds))
            if count >= limit:
                return False
            self._buckets[normalized_key] = (count + 1, reset_at)
            return True
