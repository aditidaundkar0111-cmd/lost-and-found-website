import logging
import re
from difflib import SequenceMatcher

import numpy as np
from sqlalchemy import func

from database import db
from models import Item, ItemEmbedding
from services.embedding_service import EMBEDDING_DIMENSION, EMBEDDING_PROFILE

logger = logging.getLogger(__name__)

DEFAULT_WEIGHTS = {
    "name": 0.20,
    "semantic": 0.40,
    "category": 0.15,
    "location": 0.10,
    "color": 0.10,
    "image": 0.05,
}
SIGNAL_LABELS = {
    "name": "item name",
    "semantic": "semantic embedding",
    "category": "category",
    "location": "location",
    "color": "color",
    "image": "image hash",
}
SIGNAL_SUMMARY_TEXT = {
    "name": "similar item names",
    "semantic": "similar item text",
    "category": "matching categories",
    "location": "similar locations",
    "color": "similar colors",
    "image": "visual similarity",
}
EVIDENCE_INSUFFICIENT = "Insufficient evidence"
EVIDENCE_PARTIAL = "Partial evidence"
EVIDENCE_STRONG = "Strong evidence"


def _join_phrases(values):
    if len(values) < 2:
        return values[0] if values else ""
    if len(values) == 2:
        return f"{values[0]} and {values[1]}"
    return f"{', '.join(values[:-1])}, and {values[-1]}"


def _normalize_text(value):
    if not value:
        return ""
    value = str(value).lower().strip()
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", value))


def _normalize_weights(weights=None):
    supplied = DEFAULT_WEIGHTS if weights is None else weights
    required = set(DEFAULT_WEIGHTS)
    if not isinstance(supplied, dict) or set(supplied) != required:
        raise ValueError("weights must contain exactly the six matching factors")
    normalized = {}
    for key, value in supplied.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not np.isfinite(value) or value < 0:
            raise ValueError("weights must be finite nonnegative numbers")
        normalized[key] = float(value)
    total = sum(normalized.values())
    if not np.isfinite(total) or total <= 0:
        raise ValueError("at least one matching weight must be positive")
    return {key: value / total for key, value in normalized.items()}


def _valid_embedding(value):
    if value is None:
        return None
    try:
        embedding = np.asarray(value, dtype=np.float32)
    except (TypeError, ValueError):
        return None
    if embedding.shape != (EMBEDDING_DIMENSION,) or not np.isfinite(embedding).all():
        return None
    norm = float(np.linalg.norm(embedding))
    if not np.isfinite(norm) or norm == 0:
        return None
    return embedding


def load_embedding(item_id):
    record = ItemEmbedding.query.filter_by(item_id=item_id).first()
    if not record or not record.embedding or record.model_name != EMBEDDING_PROFILE:
        return None
    try:
        return _valid_embedding(np.frombuffer(record.embedding, dtype=np.float32))
    except (TypeError, ValueError):
        logger.warning("Stored embedding could not be decoded", extra={"item_id": item_id})
        return None


def _embedding_similarity(embedding1, embedding2):
    a, b = _valid_embedding(embedding1), _valid_embedding(embedding2)
    if a is None or b is None:
        return None
    score = float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))
    if not np.isfinite(score):
        return None
    return float(np.clip(score, 0.0, 1.0))


def cosine_similarity_score(embedding1, embedding2):
    """Backward-compatible numeric cosine helper; unavailable vectors return zero."""
    score = _embedding_similarity(embedding1, embedding2)
    return score if score is not None else 0.0


def _name_similarity(name1, name2):
    a, b = _normalize_text(name1), _normalize_text(name2)
    if not a or not b:
        return None
    if a == b:
        return 1.0
    sequence_score = SequenceMatcher(None, a, b).ratio()
    tokens_a, tokens_b = set(a.split()), set(b.split())
    token_score = len(tokens_a & tokens_b) / len(tokens_a | tokens_b)
    return float(max(sequence_score, token_score))


def _category_similarity(category1, category2):
    a, b = _normalize_text(category1), _normalize_text(category2)
    if not a or not b:
        return None
    return 1.0 if a == b else 0.0


def _color_similarity(color1, color2):
    a, b = _normalize_text(color1), _normalize_text(color2)
    if not a or not b:
        return None
    if a == b:
        return 1.0
    return 0.8 if a in b or b in a else 0.0


def _location_similarity(location1, location2):
    a, b = _normalize_text(location1), _normalize_text(location2)
    if not a or not b:
        return None
    tokens_a, tokens_b = set(a.split()), set(b.split())
    jaccard = len(tokens_a & tokens_b) / len(tokens_a | tokens_b)
    return float(max(jaccard, SequenceMatcher(None, a, b).ratio()))


def _image_similarity(hash1, hash2):
    if not hash1 or not hash2:
        return None
    try:
        import imagehash

        first = imagehash.hex_to_hash(str(hash1))
        second = imagehash.hex_to_hash(str(hash2))
        if first.hash.shape != second.hash.shape or first.hash.size == 0:
            return None
        score = 1.0 - ((first - second) / first.hash.size)
        return float(np.clip(score, 0.0, 1.0)) if np.isfinite(score) else None
    except Exception:
        logger.warning("Invalid perceptual image hash; image factor omitted")
        return None


def _combine_available_scores(factors, weights):
    """Average available factors after proportionally renormalizing their weights.

    A missing factor contributes neither a zero score nor weight to the denominator.
    For example, if only name (0.20) and category (0.15) are available, their
    effective weights become 0.20/0.35 and 0.15/0.35.
    """
    available = {
        key: float(value)
        for key, value in factors.items()
        if value is not None and np.isfinite(value) and 0.0 <= value <= 1.0
    }
    available_weight = sum(weights[key] for key in available)
    if available_weight <= 0:
        return None, available
    score = sum(weights[key] * value for key, value in available.items()) / available_weight
    if not np.isfinite(score):
        return None, available
    return float(np.clip(score, 0.0, 1.0)), available


def _classify_evidence(available):
    """Classify evidence independently of score.

    Fewer than two usable factors is insufficient and is excluded from results.
    At least two factors is partial evidence unless semantic is available and
    location or image similarity is positive; that combination is strong evidence.
    Name, category, and color do not independently corroborate semantic evidence.
    """
    if len(available) < 2:
        return EVIDENCE_INSUFFICIENT
    has_corroboration = any(available.get(signal, 0.0) > 0.0 for signal in ("location", "image"))
    if "semantic" in available and has_corroboration:
        return EVIDENCE_STRONG
    return EVIDENCE_PARTIAL


def _build_explanation(available, weights, evidence_classification):
    """Explain each factor using only validated scores used by the combined score.

    Scores at or above 70% are described as matching evidence; positive scores
    below 70% are weak evidence; zero is conflicting evidence. Missing or invalid
    values are unavailable. These labels are descriptive, not probabilities.
    """
    usable = {}
    for key in DEFAULT_WEIGHTS:
        value = available.get(key) if isinstance(available, dict) else None
        if (isinstance(value, bool) or not isinstance(value, (int, float, np.number))
                or not np.isfinite(value) or not 0.0 <= value <= 1.0):
            continue
        usable[key] = float(value)

    weight_total = sum(weights.get(key, 0.0) for key in usable) if isinstance(weights, dict) else 0.0
    details = []
    grouped = {"matching": [], "weak": [], "conflicting": [], "unavailable": []}
    for key, label in SIGNAL_LABELS.items():
        value = usable.get(key)
        if value is None or weight_total <= 0:
            assessment = "unavailable"
            score_percent = None
            weight_percent = 0.0
            contribution = 0.0
        else:
            score_percent = round(value * 100, 2)
            weight_percent = weights[key] / weight_total * 100
            contribution = value * weights[key] / weight_total * 100
            assessment = "matching" if value >= 0.70 else "weak" if value > 0 else "conflicting"
        grouped[assessment].append(label)
        details.append({
            "key": key,
            "label": label,
            "availability": "available" if value is not None else "unavailable",
            "assessment": assessment,
            "score_percent": score_percent,
            "effective_weight_percent": round(weight_percent, 2),
            "weighted_contribution_points": round(contribution, 2),
        })

    positive = grouped["matching"]
    weak = grouped["weak"]
    conflicts = grouped["conflicting"]
    unavailable = grouped["unavailable"]
    if positive:
        summary = "These reports are a potential match because they show " + _join_phrases(
            [SIGNAL_SUMMARY_TEXT[key] for key in DEFAULT_WEIGHTS if SIGNAL_LABELS[key] in positive]
        ) + "."
    elif weak:
        summary = "These reports are a potential match based on weaker similarity in " + _join_phrases(
            [SIGNAL_SUMMARY_TEXT[key] for key in DEFAULT_WEIGHTS if SIGNAL_LABELS[key] in weak]
        ) + "."
    else:
        summary = "These reports are a potential match based on limited available evidence."
    if weak:
        summary += " Weaker evidence: " + _join_phrases(weak) + "."
    if conflicts:
        summary += " Conflicting evidence: " + _join_phrases(conflicts) + "."
    if unavailable:
        summary += " Unavailable evidence: " + _join_phrases(unavailable) + "."
    if evidence_classification == EVIDENCE_PARTIAL:
        summary += " Overall evidence is partial."
    elif evidence_classification == EVIDENCE_STRONG:
        summary += " Overall evidence is strong."

    explanation = [summary]
    for detail in details:
        if detail["availability"] == "unavailable":
            explanation.append(f"{detail['label']}: unavailable.")
        else:
            explanation.append(
                f"{detail['label']}: {detail['assessment']} evidence at "
                f"{detail['score_percent']}%; contributes "
                f"{detail['weighted_contribution_points']} score points."
            )
    explanation_details = {
        "summary": summary,
        "evidence_classification": evidence_classification,
        "signals": details,
        "matching_evidence": positive,
        "weak_evidence": weak,
        "conflicting_evidence": conflicts,
        "unavailable_evidence": unavailable,
    }
    return explanation, explanation_details


def find_matches(item_id, threshold=0.50, top_k=5, weights=None):
    """Return human-review recommendations with missing signals excluded and disclosed."""
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not np.isfinite(threshold) or not 0 <= threshold <= 1:
        raise ValueError("threshold must be finite and between 0 and 1")
    if type(top_k) is not int or not 1 <= top_k <= 100:
        raise ValueError("top_k must be an integer between 1 and 100")
    normalized_weights = _normalize_weights(weights)

    current_item = db.session.get(Item, item_id)
    if not current_item:
        logger.info("Match request referenced a missing item", extra={"item_id": item_id})
        return []
    if current_item.status != "approved":
        return []

    current_embedding = load_embedding(item_id)
    current_type = _normalize_text(current_item.type)
    if current_type not in {"lost", "found"}:
        logger.info("Match request has an unsupported item type", extra={"item_id": item_id})
        return []
    opposite_type = "found" if current_type == "lost" else "lost"
    candidates = Item.query.filter(
        Item.status == "approved",
        func.lower(func.trim(Item.type)) == opposite_type,
    ).all()

    candidate_ids = [candidate.id for candidate in candidates]
    records = ItemEmbedding.query.filter(
        ItemEmbedding.item_id.in_(candidate_ids),
        ItemEmbedding.model_name == EMBEDDING_PROFILE,
    ).all() if candidate_ids else []
    embeddings = {}
    for record in records:
        try:
            embeddings[record.item_id] = _valid_embedding(np.frombuffer(record.embedding, dtype=np.float32))
        except (TypeError, ValueError):
            embeddings[record.item_id] = None

    results = []
    for candidate in candidates:
        factors = {
            "name": _name_similarity(current_item.item_name, candidate.item_name),
            "semantic": _embedding_similarity(current_embedding, embeddings.get(candidate.id)),
            "category": _category_similarity(current_item.category, candidate.category),
            "location": _location_similarity(current_item.location, candidate.location),
            "color": _color_similarity(current_item.color, candidate.color),
            "image": _image_similarity(current_item.image_hash, candidate.image_hash),
        }
        score, available = _combine_available_scores(factors, normalized_weights)
        evidence_classification = _classify_evidence(available)
        if evidence_classification == EVIDENCE_INSUFFICIENT or score is None or score < threshold:
            continue
        components = {key: round((available.get(key) or 0.0) * 100, 2) for key in DEFAULT_WEIGHTS}
        explanation, explanation_details = _build_explanation(available, normalized_weights, evidence_classification)
        missing_signals = [SIGNAL_LABELS[key] for key in DEFAULT_WEIGHTS if key not in available]
        results.append({
            "item": candidate,
            "combined_score": round(score * 100, 2),
            "components": components,
            "availability": {key: key in available for key in DEFAULT_WEIGHTS},
            "missing_signals": missing_signals,
            "evidence_classification": evidence_classification,
            "explanation": explanation,
            "explanation_details": explanation_details,
            "_score_value": score,
        })

    results.sort(key=lambda result: (-result["_score_value"], result["item"].id))
    for result in results:
        result.pop("_score_value")
    return results[:top_k]
