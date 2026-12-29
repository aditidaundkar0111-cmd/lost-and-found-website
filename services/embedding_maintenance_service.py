"""Safe, explicit maintenance operations for stored item embeddings."""

import logging

import numpy as np

from database import db
from models import Item, ItemEmbedding
from services import embedding_service
from services.embedding_service import EMBEDDING_DIMENSION, EMBEDDING_PROFILE, MODEL_NAME

logger = logging.getLogger(__name__)

PROFILE_CURRENT = "current"
PROFILE_MISSING = "missing"
PROFILE_INVALID = "invalid"
PROFILE_LEGACY = "legacy"
PROFILE_OUTDATED = "outdated"
DEFAULT_BATCH_SIZE = 100
MAX_BATCH_SIZE = 500


def _decode_valid_embedding(record):
    if record is None or not record.embedding:
        return None
    try:
        vector = np.frombuffer(record.embedding, dtype=np.float32)
    except (TypeError, ValueError):
        return None
    if vector.shape != (EMBEDDING_DIMENSION,) or not np.isfinite(vector).all():
        return None
    norm = float(np.linalg.norm(vector))
    if not np.isfinite(norm) or norm == 0:
        return None
    return vector


def classify_embedding_record(record):
    """Return missing, invalid, legacy, outdated, or current without changing data."""
    if record is None:
        return PROFILE_MISSING
    if _decode_valid_embedding(record) is None:
        return PROFILE_INVALID
    if record.model_name == EMBEDDING_PROFILE:
        return PROFILE_CURRENT
    if record.model_name == MODEL_NAME:
        return PROFILE_LEGACY
    return PROFILE_OUTDATED


def _validated_vector(item, generator):
    vector = np.asarray(generator(item), dtype=np.float32)
    if vector.shape != (EMBEDDING_DIMENSION,) or not np.isfinite(vector).all():
        raise ValueError("embedding generator returned an invalid vector")
    norm = float(np.linalg.norm(vector))
    if not np.isfinite(norm) or norm == 0:
        raise ValueError("embedding generator returned a zero or invalid vector")
    return vector


def _validate_batch_parameters(batch_size, after_item_id):
    if type(batch_size) is not int or not 1 <= batch_size <= MAX_BATCH_SIZE:
        raise ValueError(f"batch_size must be an integer from 1 to {MAX_BATCH_SIZE}")
    if type(after_item_id) is not int or after_item_id < 0:
        raise ValueError("after_item_id must be a nonnegative integer")


def regenerate_embeddings(batch_size=DEFAULT_BATCH_SIZE, after_item_id=0, embedding_generator=None):
    """Regenerate stale/missing vectors in one bounded, retry-safe ID-ordered batch.

    All item statuses are eligible; status and image fields are never modified.
    Successful records are committed individually. Generation and validation
    complete before an existing row is updated, and a failed commit is rolled
    back so a previously stored vector remains intact.
    """
    _validate_batch_parameters(batch_size, after_item_id)
    total_eligible = Item.query.count()
    page = (Item.query.filter(Item.id > after_item_id)
            .order_by(Item.id.asc())
            .limit(batch_size + 1)
            .all())
    has_more = len(page) > batch_size
    items = page[:batch_size]
    if items:
        records = ItemEmbedding.query.filter(ItemEmbedding.item_id.in_([item.id for item in items])).all()
        record_by_item = {record.item_id: record for record in records}
    else:
        record_by_item = {}

    profile_counts = {PROFILE_MISSING: 0, PROFILE_INVALID: 0, PROFILE_LEGACY: 0, PROFILE_OUTDATED: 0}
    current_count = 0
    targets = []
    for item in items:
        record = record_by_item.get(item.id)
        profile = classify_embedding_record(record)
        if profile == PROFILE_CURRENT:
            current_count += 1
        else:
            profile_counts[profile] += 1
            targets.append((item, record))

    result = {
        "total_eligible_items": total_eligible,
        "processed_items": len(items),
        "already_current_embeddings": current_count,
        "successfully_regenerated": 0,
        "failed_generations": 0,
        "missing_or_invalid_records": profile_counts[PROFILE_MISSING] + profile_counts[PROFILE_INVALID],
        "missing_records": profile_counts[PROFILE_MISSING],
        "invalid_records": profile_counts[PROFILE_INVALID],
        "legacy_embeddings": profile_counts[PROFILE_LEGACY],
        "outdated_profile_embeddings": profile_counts[PROFILE_OUTDATED],
        "after_item_id": after_item_id,
        "last_processed_item_id": items[-1].id if items else after_item_id,
        "next_after_item_id": items[-1].id if has_more and items else None,
        "has_more": has_more,
    }
    if not targets:
        return result

    generator = embedding_generator
    if generator is None:
        try:
            # get_model() returns the existing process-level cached model.
            embedding_service.get_model()
            generator = embedding_service.generate_embedding
        except Exception as exc:
            logger.error("Embedding model initialization failed during maintenance", extra={"error_type": type(exc).__name__})
            result["failed_generations"] = len(targets)
            result["failure_reason"] = type(exc).__name__
            return result

    for item, record in targets:
        try:
            vector = _validated_vector(item, generator)
            if record is None:
                record = ItemEmbedding(item_id=item.id, embedding=vector.tobytes(), model_name=EMBEDDING_PROFILE)
                db.session.add(record)
            else:
                record.embedding = vector.tobytes()
                record.model_name = EMBEDDING_PROFILE
            db.session.commit()
            result["successfully_regenerated"] += 1
        except Exception as exc:
            db.session.rollback()
            result["failed_generations"] += 1
            logger.error("Embedding regeneration failed", extra={"error_type": type(exc).__name__})
            # Keep identifiers and exception text private; expose only a safe category.
            failure_reasons = result.setdefault("failure_reasons", {})
            failure_reasons[type(exc).__name__] = failure_reasons.get(type(exc).__name__, 0) + 1
    return result
