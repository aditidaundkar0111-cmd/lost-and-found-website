"""Reproducible evaluation of explicitly labeled lost/found item pairs.

Evaluation runs in a disposable SQLite database and never opens the configured
development database. Dataset labels are consumed as supplied and are not used
to change weights, thresholds, or matching behavior.
"""

import argparse
import hashlib
import json
import logging
import math
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app import create_app
from database import db
from models import Item, ItemEmbedding, User
from services.embedding_service import EMBEDDING_DIMENSION, EMBEDDING_PROFILE, MODEL_NAME, generate_embedding
from services.matching_service import DEFAULT_WEIGHTS, EVIDENCE_INSUFFICIENT, find_matches

logger = logging.getLogger(__name__)
DEFAULT_THRESHOLD = 0.50
DEFAULT_K = 5
DEFAULT_DATASET = PROJECT_ROOT / "evaluation" / "test_cases.json"
DEFAULT_REPORT = PROJECT_ROOT / "evaluation" / "evaluation_report.json"
ITEM_FIELDS = ("name", "category", "color", "description", "location", "image_hash")


def _ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def calculate_classification_metrics(y_true, y_pred):
    """Return pair-level precision, recall, F1, and confusion counts.

    Undefined precision/recall/F1 values are ``None`` rather than fabricated
    zeroes when their denominators are empty.
    """
    if len(y_true) != len(y_pred):
        raise ValueError("y_true and y_pred must have the same length")
    if any(type(value) is not bool for value in tuple(y_true) + tuple(y_pred)):
        raise ValueError("classification labels and predictions must be booleans")

    tp = sum(actual and predicted for actual, predicted in zip(y_true, y_pred))
    fp = sum((not actual) and predicted for actual, predicted in zip(y_true, y_pred))
    tn = sum((not actual) and (not predicted) for actual, predicted in zip(y_true, y_pred))
    fn = sum(actual and (not predicted) for actual, predicted in zip(y_true, y_pred))
    precision = _ratio(tp, tp + fp)
    recall = _ratio(tp, tp + fn)
    f1 = _ratio(2 * tp, 2 * tp + fp + fn)
    return {
        "precision": precision,
        "recall": recall,
        "f1_score": f1,
        "confusion_matrix": {"tp": tp, "fp": fp, "tn": tn, "fn": fn},
    }


def calculate_ranking_metrics(labels, scores, k=DEFAULT_K):
    """Calculate global labeled-pair Precision@K and Recall@K.

    Ties retain input order. The precision denominator is min(K, pair count);
    recall is undefined (``None``) when there are no positive pairs.
    """
    if len(labels) != len(scores):
        raise ValueError("labels and scores must have the same length")
    if type(k) is not int or k < 1:
        raise ValueError("k must be a positive integer")
    if any(type(label) is not bool for label in labels):
        raise ValueError("ranking labels must be booleans")
    for score in scores:
        if score is not None and (isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score)):
            raise ValueError("ranking scores must be finite numbers or None")

    order = sorted(
        range(len(labels)),
        key=lambda index: (scores[index] is None, -(scores[index] or 0.0), index),
    )
    cutoff = min(k, len(order))
    relevant_at_k = sum(labels[index] for index in order[:cutoff])
    positive_count = sum(labels)
    return {
        "k": k,
        "evaluated_at": cutoff,
        "precision_at_k": _ratio(relevant_at_k, cutoff),
        "recall_at_k": _ratio(relevant_at_k, positive_count),
        "positive_pairs_in_top_k": relevant_at_k,
    }, order


def validate_dataset_records(records):
    """Keep valid existing pair records and report invalid rows by position."""
    if not isinstance(records, list):
        return [], [{"record_index": None, "reason": "dataset root must be a JSON array"}]

    valid = []
    invalid = []
    for index, record in enumerate(records, start=1):
        reason = None
        if not isinstance(record, dict):
            reason = "record must be a JSON object"
        elif type(record.get("is_match")) is not bool:
            reason = "is_match must be an explicit boolean ground-truth label"
        else:
            for side in ("lost", "found"):
                item = record.get(side)
                if not isinstance(item, dict):
                    reason = f"{side} must be a JSON object"
                    break
                for field in ("name", "category"):
                    value = item.get(field)
                    if not isinstance(value, str) or not value.strip():
                        reason = f"{side}.{field} must be a non-empty string"
                        break
                if reason:
                    break
                for field in ITEM_FIELDS:
                    value = item.get(field)
                    if value is not None and not isinstance(value, str):
                        reason = f"{side}.{field} must be a string or null"
                        break
                if reason:
                    break
        if reason:
            invalid.append({"record_index": index, "reason": reason})
        else:
            valid.append({"record_index": index, **record})
    return valid, invalid


def _read_dataset(path):
    path = Path(path)
    try:
        raw_bytes = path.read_bytes()
        records = json.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return [], [{"record_index": None, "reason": f"dataset could not be read: {type(exc).__name__}"}], None, None
    valid, invalid = validate_dataset_records(records)
    source_count = len(records) if isinstance(records, list) else None
    return valid, invalid, hashlib.sha256(raw_bytes).hexdigest(), source_count


def _clear_pair_records():
    db.session.query(ItemEmbedding).delete(synchronize_session=False)
    db.session.query(Item).delete(synchronize_session=False)
    db.session.query(User).delete(synchronize_session=False)
    db.session.commit()


def _insert_item(user_id, values, item_type):
    item = Item(
        user_id=user_id,
        item_name=values["name"],
        category=values["category"],
        type=item_type,
        color=values.get("color"),
        description=values.get("description"),
        location=values.get("location"),
        image_hash=values.get("image_hash"),
        status="approved",
    )
    db.session.add(item)
    db.session.flush()
    return item


def _store_embedding(item, embedding_generator):
    try:
        vector = np.asarray(embedding_generator(item), dtype=np.float32)
        if vector.shape != (EMBEDDING_DIMENSION,) or not np.isfinite(vector).all() or not np.linalg.norm(vector):
            return False
        db.session.add(ItemEmbedding(item_id=item.id, embedding=vector.tobytes(), model_name=EMBEDDING_PROFILE))
        return True
    except Exception as exc:
        logger.warning("Evaluation embedding unavailable", extra={"error_type": type(exc).__name__})
        return False


def _evaluate_valid_pairs(records, *, k, threshold, embedding_generator):
    pair_results = []
    embedding_failures = 0
    with tempfile.TemporaryDirectory(prefix="lost-found-evaluation-") as temp_dir:
        database_path = (Path(temp_dir) / "evaluation.sqlite").as_posix()
        app = create_app({
            "TESTING": True,
            "SECRET_KEY": "evaluation-only-temporary-key",
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{database_path}",
            "UPLOAD_FOLDER": str(Path(temp_dir) / "uploads"),
        })
        with app.app_context():
            db.create_all()
            for record in records:
                _clear_pair_records()
                user = User(
                    name="Evaluation User",
                    email=f"evaluation-{record['record_index']}@example.invalid",
                    password="not-used-for-evaluation",
                )
                db.session.add(user)
                db.session.flush()
                lost = _insert_item(user.id, record["lost"], "lost")
                found = _insert_item(user.id, record["found"], "found")
                for item in (lost, found):
                    if not _store_embedding(item, embedding_generator):
                        embedding_failures += 1
                db.session.commit()

                matches = find_matches(lost.id, threshold=0.0, top_k=1)
                match = next((candidate for candidate in matches if candidate["item"].id == found.id), None)
                threshold_matches = find_matches(lost.id, threshold=threshold, top_k=1)
                predicted = any(candidate["item"].id == found.id for candidate in threshold_matches)
                if match is None:
                    score = None
                    available_signals = []
                    evidence = EVIDENCE_INSUFFICIENT
                else:
                    score = match["combined_score"] / 100.0
                    available_signals = [name for name, available in match["availability"].items() if available]
                    evidence = match["evidence_classification"]
                pair_results.append({
                    "pair_id": f"pair-{record['record_index']:04d}",
                    "record_index": record["record_index"],
                    "ground_truth": record["is_match"],
                    "predicted_match": predicted,
                    "similarity_score": round(score * 100, 2) if score is not None else None,
                    "available_signals": available_signals,
                    "evidence_classification": evidence,
                })
            db.session.remove()
            db.engine.dispose()
    return pair_results, embedding_failures


def evaluate_dataset(dataset_path=DEFAULT_DATASET, *, output_path=None, k=DEFAULT_K, embedding_generator=None):
    """Evaluate labeled pairs without touching the configured application database."""
    if type(k) is not int or k < 1:
        raise ValueError("k must be a positive integer")
    valid_records, invalid_records, dataset_sha256, source_record_count = _read_dataset(dataset_path)
    pair_results, embedding_failures = _evaluate_valid_pairs(
        valid_records,
        k=k,
        threshold=DEFAULT_THRESHOLD,
        embedding_generator=embedding_generator or generate_embedding,
    )
    labels = [record["ground_truth"] for record in pair_results]
    predictions = [record["predicted_match"] for record in pair_results]
    scores = [record["similarity_score"] / 100 if record["similarity_score"] is not None else None for record in pair_results]
    classification = calculate_classification_metrics(labels, predictions)
    ranking, rank_order = calculate_ranking_metrics(labels, scores, k)
    for rank, pair_index in enumerate(rank_order, start=1):
        pair_results[pair_index]["ranking_position"] = rank

    report = {
        "report_version": 1,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "dataset": {
            "path": str(Path(dataset_path).resolve()),
            "sha256": dataset_sha256,
            "source_records": source_record_count,
            "evaluated_pairs": len(pair_results),
            "positive_pairs": sum(labels),
            "negative_pairs": len(labels) - sum(labels),
            "invalid_records": invalid_records,
        },
        "configuration": {
            "classification_threshold": DEFAULT_THRESHOLD,
            "ranking_k": k,
            "ranking_tie_break": "original dataset order",
            "weights": DEFAULT_WEIGHTS,
            "model_name": MODEL_NAME,
            "embedding_profile": EMBEDDING_PROFILE,
            "random_seed": None,
        },
        "pair_level_classification": classification,
        "pair_level_ranking": {
            **ranking,
            "scope": "all explicitly labeled pair records ranked globally by similarity",
            "limitation": "The dataset has no query-group identifiers; this is not per-query candidate retrieval evaluation.",
        },
        "embedding_generation_failures": embedding_failures,
        "pair_results": pair_results,
        "limitations": [
            "The dataset contains only explicitly labeled pairs and is too small for reliable generalization claims.",
            "These examples are not established as representative of real campus traffic.",
            "The dataset is evaluation-only and must not be used to tune weights or thresholds.",
        ],
    }
    if output_path is not None:
        write_report(report, output_path)
    return report


def write_report(report, path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--output", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--k", type=int, default=DEFAULT_K)
    args = parser.parse_args(argv)
    report = evaluate_dataset(args.dataset, output_path=args.output, k=args.k)
    print(json.dumps({
        "report": str(args.output.resolve()),
        "evaluated_pairs": report["dataset"]["evaluated_pairs"],
        "positive_pairs": report["dataset"]["positive_pairs"],
        "negative_pairs": report["dataset"]["negative_pairs"],
        "pair_level_classification": report["pair_level_classification"],
        "pair_level_ranking": report["pair_level_ranking"],
        "embedding_generation_failures": report["embedding_generation_failures"],
    }, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
