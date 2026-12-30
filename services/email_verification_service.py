"""Email verification token operations and resend throttling."""

import hashlib
import hmac
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import update

from database import db
from models import EmailVerificationToken, User


TOKEN_TTL_HOURS = 24


class EmailAlreadyVerified(Exception):
    """Raised when a concurrent request verifies the account before a resend."""


def utc_now_naive():
    """Return UTC as a naive value, matching the project's DateTime columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def token_digest(raw_token):
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def account_throttle_key(email):
    """Return a non-reversible key so normalized addresses are not kept in throttle state."""
    return hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()


def _begin_sqlite_write_transaction():
    """Acquire SQLite's writer reservation before reading verification state.

    SQLite has no row-level SELECT FOR UPDATE. BEGIN IMMEDIATE serializes this
    short token transaction before any reads; MySQL uses the user-row lock below.
    """
    if db.engine.dialect.name == "sqlite":
        db.session.connection().exec_driver_sql("BEGIN IMMEDIATE")


def _lock_user_row(user_id):
    """Serialize verification writes by user on MySQL and SQLite.

    MySQL takes a row lock for the no-op UPDATE. SQLite ignores SELECT FOR UPDATE,
    but its UPDATE acquires the database write lock before token rows are changed.
    Both issuance and consumption use this as their first write, then lock token
    rows, keeping a consistent lock order.
    """
    db.session.execute(
        update(User)
        .where(User.id == user_id)
        .values(email_verified=User.email_verified)
        .execution_options(synchronize_session=False)
    )
    user = (
        User.query.filter_by(id=user_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    return user


def create_verification_token(user_id, ttl_hours=TOKEN_TTL_HOURS):
    if type(ttl_hours) not in (int, float) or not 1 <= ttl_hours <= 168:
        raise ValueError("Verification token lifetime must be between 1 and 168 hours.")
    raw_token = secrets.token_urlsafe(32)
    now = utc_now_naive()
    try:
        _begin_sqlite_write_transaction()
        user = _lock_user_row(user_id)
        if user is None:
            raise ValueError("Verification account does not exist.")
        if user.email_verified:
            raise EmailAlreadyVerified
        EmailVerificationToken.query.filter_by(
            user_id=user_id, used_at=None, invalidated_at=None
        ).update({"invalidated_at": now}, synchronize_session=False)
        record = EmailVerificationToken(
            user_id=user_id,
            token_hash=token_digest(raw_token),
            created_at=now,
            expires_at=now + timedelta(hours=ttl_hours),
        )
        db.session.add(record)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return raw_token, record


def get_valid_verification_token(raw_token, *, lock=False):
    if not isinstance(raw_token, str) or not raw_token or len(raw_token) > 200:
        return None
    digest = token_digest(raw_token)
    query = EmailVerificationToken.query.filter_by(token_hash=digest)
    if lock:
        query = query.with_for_update().populate_existing()
    record = query.first()
    if record is None or not hmac.compare_digest(record.token_hash, digest):
        return None
    now = utc_now_naive()
    if record.used_at is not None or record.invalidated_at is not None or record.expires_at <= now:
        return None
    return record


def verify_email(raw_token):
    """Atomically verify the account and consume its token once."""
    try:
        _begin_sqlite_write_transaction()
    except Exception:
        db.session.rollback()
        raise
    candidate = get_valid_verification_token(raw_token)
    if candidate is None:
        db.session.rollback()
        return False
    try:
        user = _lock_user_row(candidate.user_id)
    except Exception:
        db.session.rollback()
        raise
    if user is None or user.email_verified:
        db.session.rollback()
        return False

    # Re-read after acquiring the user lock. Another request may have consumed
    # or invalidated the candidate while this request waited for the lock.
    record = get_valid_verification_token(raw_token, lock=True)
    if record is None or record.user_id != user.id:
        db.session.rollback()
        return False

    now = utc_now_naive()
    try:
        user.email_verified = True
        record.used_at = now
        EmailVerificationToken.query.filter(
            EmailVerificationToken.user_id == record.user_id,
            EmailVerificationToken.id != record.id,
            EmailVerificationToken.used_at.is_(None),
            EmailVerificationToken.invalidated_at.is_(None),
        ).update({"invalidated_at": now}, synchronize_session=False)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return True


def invalidate_verification_token(record):
    """Revoke an issued token after delivery fails."""
    if record is None or record.used_at is not None or record.invalidated_at is not None:
        return
    try:
        record.invalidated_at = utc_now_naive()
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise


class RequestThrottle:
    """Thread-safe fixed-window throttle for a single application process."""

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
