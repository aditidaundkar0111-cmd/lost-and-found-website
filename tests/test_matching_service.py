import numpy as np
import pytest
from uuid import uuid4

from database import db
from models import Item, ItemEmbedding, User
from services import matching_service as matching
from services.embedding_service import EMBEDDING_DIMENSION, EMBEDDING_PROFILE, build_item_text


def _unit_vector(index=0):
    vector = np.zeros(EMBEDDING_DIMENSION, dtype=np.float32)
    vector[index] = 1.0
    return vector


def _items(app, current_type="lost", candidate_types=("found",), *, current=None, candidates=None,
           current_embedding=True, candidate_embeddings=True, status="approved"):
    current = current or {}
    candidates = candidates or [{} for _ in candidate_types]
    with app.app_context():
        user = User(name="Matching Test", email=f"matching-test-{uuid4().hex}@example.edu", password="hash")
        db.session.add(user)
        db.session.flush()
        current_item = Item(
            user_id=user.id, item_name=current.get("name", "Blue backpack"),
            category=current.get("category", "Bags"), type=current_type,
            color=current.get("color", "Blue"), location=current.get("location", "North Library"),
            description=current.get("description", "Canvas backpack"), image_hash=current.get("image_hash"),
            status=current.get("status", status),
        )
        db.session.add(current_item)
        db.session.flush()
        if current_embedding:
            db.session.add(ItemEmbedding(item_id=current_item.id, embedding=_unit_vector().tobytes(), model_name=EMBEDDING_PROFILE))
        candidate_items = []
        for index, (candidate_type, attrs) in enumerate(zip(candidate_types, candidates)):
            candidate = Item(
                user_id=user.id, item_name=attrs.get("name", "Blue backpack"),
                category=attrs.get("category", "Bags"), type=candidate_type,
                color=attrs.get("color", "Blue"), location=attrs.get("location", "North Library"),
                description=attrs.get("description", "Canvas backpack"), image_hash=attrs.get("image_hash"),
                status=attrs.get("status", "approved"),
            )
            db.session.add(candidate)
            db.session.flush()
            if candidate_embeddings:
                db.session.add(ItemEmbedding(item_id=candidate.id, embedding=_unit_vector().tobytes(), model_name=EMBEDDING_PROFILE))
            candidate_items.append(candidate)
        db.session.commit()
        return current_item.id, [item.id for item in candidate_items]


def test_name_similarity_factor():
    assert matching._name_similarity("Blue backpack", "blue backpack") == 1.0
    assert matching._name_similarity("wallet", "earbuds") < 0.5
    assert matching._name_similarity("", "earbuds") is None


def test_semantic_similarity_factor_and_invalid_vectors():
    same = _unit_vector()
    orthogonal = _unit_vector(1)
    assert matching.cosine_similarity_score(same, same) == pytest.approx(1.0)
    assert matching.cosine_similarity_score(same, orthogonal) == pytest.approx(0.0)
    assert matching._embedding_similarity(np.full(EMBEDDING_DIMENSION, np.nan), same) is None
    assert matching._embedding_similarity(np.zeros(EMBEDDING_DIMENSION), same) is None
    assert matching._embedding_similarity([1, 2], same) is None


def test_category_similarity_factor():
    assert matching._category_similarity("Bags", "bags") == 1.0
    assert matching._category_similarity("Bags", "Electronics") == 0.0
    assert matching._category_similarity(None, "Bags") is None


def test_location_similarity_factor():
    assert matching._location_similarity("North Library", "North Library") == 1.0
    assert 0.0 <= matching._location_similarity("Library", "South Hall") <= 1.0
    assert matching._location_similarity("", "Library") is None


def test_color_similarity_factor():
    assert matching._color_similarity("blue", "blue") == 1.0
    assert matching._color_similarity("dark blue", "blue") == 0.8
    assert matching._color_similarity("red", "blue") == 0.0
    assert matching._color_similarity(None, "blue") is None


def test_image_hash_factor_valid_invalid_and_missing():
    black = "0000000000000000"
    white = "ffffffffffffffff"
    assert matching._image_similarity(black, black) == 1.0
    assert matching._image_similarity(black, white) == 0.0
    assert matching._image_similarity(black, "0000000000000001") == pytest.approx(63 / 64)
    assert matching._image_similarity("not-a-hash", black) is None
    assert matching._image_similarity("000000000000000g", black) is None
    assert matching._image_similarity(None, black) is None


def test_missing_signals_are_excluded_and_disclosed(app):
    item_id, _ = _items(app, current={"color": None, "location": None}, candidates=[{"color": None, "location": None}])
    with app.app_context():
        result = matching.find_matches(item_id, threshold=1.0)[0]
    assert result["combined_score"] == 100.0
    assert result["availability"]["color"] is False
    assert result["availability"]["location"] is False
    assert result["availability"]["image"] is False
    assert "semantic embedding" not in result["missing_signals"]
    assert any("unavailable" in line for line in result["explanation"])
    details = result["explanation_details"]
    assert details["evidence_classification"] == result["evidence_classification"]
    assert "image hash" in details["unavailable_evidence"]
    assert next(signal for signal in details["signals"] if signal["key"] == "image")["availability"] == "unavailable"


def test_strong_evidence_explains_each_signal_and_its_contribution(app):
    item_id, _ = _items(app)
    with app.app_context():
        result = matching.find_matches(item_id, threshold=0.0)[0]
    details = result["explanation_details"]
    assert result["evidence_classification"] == matching.EVIDENCE_STRONG
    assert details["evidence_classification"] == result["evidence_classification"]
    assert len(details["signals"]) == 6
    assert "potential match" in details["summary"].lower()
    assert "location" in details["matching_evidence"]
    assert "unavailable evidence" in details["summary"].lower()
    assert all("weighted_contribution_points" in signal for signal in details["signals"])


def test_conflicting_signals_are_distinguished_from_matching_evidence(app):
    item_id, _ = _items(
        app,
        current={"name": "Wallet alpha", "category": "Wallet", "color": "Brown", "location": "aaaa"},
        candidates=[{"name": "Other beta", "category": "Bag", "color": "Blue", "location": "zzzz"}],
    )
    with app.app_context():
        result = matching.find_matches(item_id, threshold=0.0)[0]
    details = result["explanation_details"]
    statuses = {signal["key"]: signal["assessment"] for signal in details["signals"]}
    assert statuses["semantic"] == "matching"
    assert statuses["category"] == "conflicting"
    assert statuses["color"] == "conflicting"
    assert statuses["location"] == "conflicting"
    assert "category" in details["conflicting_evidence"]
    assert "conflicting evidence" in details["summary"].lower()
    assert result["evidence_classification"] == matching.EVIDENCE_PARTIAL


def test_explanations_handle_empty_and_invalid_component_data():
    empty, empty_details = matching._build_explanation({}, matching.DEFAULT_WEIGHTS, matching.EVIDENCE_INSUFFICIENT)
    assert empty
    assert all(signal["availability"] == "unavailable" for signal in empty_details["signals"])
    invalid = {"semantic": float("nan"), "name": True, "category": 1.5, "image": float("inf")}
    explanation, details = matching._build_explanation(invalid, matching.DEFAULT_WEIGHTS, matching.EVIDENCE_PARTIAL)
    assert explanation[0] == details["summary"]
    assert details["matching_evidence"] == []
    assert set(details["unavailable_evidence"]) == {
        "item name", "semantic embedding", "category", "location", "color", "image hash",
    }


def test_explanation_contributions_reconcile_with_combined_score(app):
    item_id, _ = _items(app, current={"location": "North Library"}, candidates=[{"location": "South Hall"}])
    with app.app_context():
        result = matching.find_matches(item_id, threshold=0.0)[0]
    contribution_total = sum(signal["weighted_contribution_points"] for signal in result["explanation_details"]["signals"])
    assert contribution_total == pytest.approx(result["combined_score"], abs=0.04)


def test_missing_and_legacy_embeddings_remain_matchable_without_semantic_factor(app):
    item_id, candidate_ids = _items(app, current_embedding=False, candidate_embeddings=False)
    with app.app_context():
        result = matching.find_matches(item_id, threshold=1.0)
    assert [candidate["item"].id for candidate in result] == candidate_ids
    assert result[0]["availability"]["semantic"] is False
    assert "semantic embedding" in result[0]["missing_signals"]
    with app.app_context():
        legacy = ItemEmbedding(item_id=item_id, embedding=_unit_vector().tobytes(), model_name="all-MiniLM-L6-v2")
        db.session.add(legacy)
        db.session.commit()
        assert matching.load_embedding(item_id) is None
        legacy.embedding = b"malformed-vector-bytes"
        legacy.model_name = EMBEDDING_PROFILE
        db.session.commit()
        assert matching.load_embedding(item_id) is None


def test_weight_normalization_and_invalid_weights():
    assert matching.DEFAULT_WEIGHTS == {
        "name": 0.20, "semantic": 0.40, "category": 0.15,
        "location": 0.10, "color": 0.10, "image": 0.05,
    }
    weights = {name: 2 for name in matching.DEFAULT_WEIGHTS}
    normalized = matching._normalize_weights(weights)
    assert sum(normalized.values()) == pytest.approx(1.0)
    assert set(normalized) == set(matching.DEFAULT_WEIGHTS)
    for invalid in (
        {"name": -1},
        {**matching.DEFAULT_WEIGHTS, "image": float("nan")},
        {**matching.DEFAULT_WEIGHTS, "image": float("inf")},
        {**matching.DEFAULT_WEIGHTS, "image": True},
        {name: 0 for name in matching.DEFAULT_WEIGHTS},
        {**matching.DEFAULT_WEIGHTS, "unexpected": 1},
    ):
        with pytest.raises(ValueError):
            matching._normalize_weights(invalid)


def test_available_factor_weights_are_renormalized():
    normalized = matching._normalize_weights()
    score, available = matching._combine_available_scores(
        {"name": 1.0, "semantic": None, "category": 0.0,
         "location": None, "color": None, "image": None},
        normalized,
    )
    assert available == {"name": 1.0, "category": 0.0}
    assert score == pytest.approx(0.20 / (0.20 + 0.15))


def test_single_high_factor_is_excluded_as_insufficient_evidence(app, monkeypatch):
    item_id, _ = _items(
        app,
        current={"color": None, "location": None},
        candidates=[{"color": None, "location": None}],
        current_embedding=False,
        candidate_embeddings=False,
    )
    monkeypatch.setattr(matching, "_embedding_similarity", lambda *args: None)
    monkeypatch.setattr(matching, "_category_similarity", lambda *args: None)
    monkeypatch.setattr(matching, "_location_similarity", lambda *args: None)
    monkeypatch.setattr(matching, "_color_similarity", lambda *args: None)
    monkeypatch.setattr(matching, "_image_similarity", lambda *args: None)
    assert matching._classify_evidence({"name": 1.0}) == matching.EVIDENCE_INSUFFICIENT
    with app.app_context():
        assert matching.find_matches(item_id, threshold=0.0) == []


def test_two_usable_factors_are_partial_evidence(app):
    item_id, _ = _items(
        app,
        current={"color": None, "location": None},
        candidates=[{"color": None, "location": None}],
        current_embedding=False,
        candidate_embeddings=False,
    )
    with app.app_context():
        results = matching.find_matches(item_id, threshold=1.0)
    assert len(results) == 1
    assert results[0]["availability"]["name"] is True
    assert results[0]["availability"]["category"] is True
    assert results[0]["evidence_classification"] == matching.EVIDENCE_PARTIAL


@pytest.mark.parametrize(
    ("current", "candidate", "expected"),
    [
        (
            {"name": "Wallet alpha", "category": "Accessories", "color": None,
             "location": "North Library", "image_hash": None},
            {"name": "Other beta", "category": "Electronics", "color": None,
             "location": "North Library", "image_hash": None},
            matching.EVIDENCE_STRONG,
        ),
        (
            {"name": "Wallet alpha", "category": "Accessories", "color": None,
             "location": None, "image_hash": "0000000000000000"},
            {"name": "Other beta", "category": "Electronics", "color": None,
             "location": None, "image_hash": "0000000000000000"},
            matching.EVIDENCE_STRONG,
        ),
        (
            {"name": "Wallet alpha", "category": "Bags", "color": "Blue",
             "location": None, "image_hash": None},
            {"name": "Other beta", "category": "Bags", "color": "Blue",
             "location": None, "image_hash": None},
            matching.EVIDENCE_PARTIAL,
        ),
    ],
)
def test_semantic_evidence_classification(app, current, candidate, expected):
    item_id, _ = _items(app, current=current, candidates=[candidate])
    with app.app_context():
        results = matching.find_matches(item_id, threshold=0.0)
    assert len(results) == 1
    assert results[0]["availability"]["semantic"] is True
    assert results[0]["evidence_classification"] == expected


@pytest.mark.parametrize(
    ("current", "candidate"),
    [
        (
            {"name": "Wallet alpha", "location": "aaaa", "image_hash": None},
            {"name": "Other beta", "location": "zzzz", "image_hash": None},
        ),
        (
            {"name": "Wallet alpha", "location": None, "image_hash": "0000000000000000"},
            {"name": "Other beta", "location": None, "image_hash": "ffffffffffffffff"},
        ),
    ],
)
def test_zero_location_or_image_score_does_not_corroborate_semantic(app, current, candidate):
    item_id, _ = _items(app, current=current, candidates=[candidate])
    with app.app_context():
        results = matching.find_matches(item_id, threshold=0.0)
    assert len(results) == 1
    assert results[0]["availability"]["semantic"] is True
    assert results[0]["evidence_classification"] == matching.EVIDENCE_PARTIAL


def test_malformed_candidate_embedding_is_unavailable(app):
    item_id, candidate_ids = _items(app)
    with app.app_context():
        record = ItemEmbedding.query.filter_by(item_id=candidate_ids[0]).one()
        record.embedding = b"malformed candidate embedding"
        db.session.commit()
        results = matching.find_matches(item_id, threshold=1.0)
    assert len(results) == 1
    assert results[0]["availability"]["semantic"] is False
    assert results[0]["evidence_classification"] == matching.EVIDENCE_PARTIAL


def test_threshold_boundaries(app):
    exact_id, exact_candidate_ids = _items(app, current={"name": "Exact match"}, candidates=[{"name": "Exact match"}])
    no_match_id, _ = _items(app, current={"name": "Alpha"}, candidates=[{"name": "Omega"}])
    name_only = {"name": 1, "semantic": 0, "category": 0, "location": 0, "color": 0, "image": 0}
    with app.app_context():
        assert len(matching.find_matches(exact_id, threshold=1.0)) == 1
        db.session.get(Item, exact_candidate_ids[0]).status = "resolved"
        db.session.commit()
        assert len(matching.find_matches(no_match_id, threshold=0.0, weights=name_only)) == 1
        assert matching.find_matches(no_match_id, threshold=0.3, weights=name_only) == []
        with pytest.raises(ValueError):
            matching.find_matches(exact_id, threshold=float("inf"))


@pytest.mark.parametrize(("current_type", "candidate_type"), [("lost", "found"), ("found", "lost")])
def test_matching_works_in_both_directions(app, current_type, candidate_type):
    item_id, candidate_ids = _items(app, current_type=current_type, candidate_types=(candidate_type,))
    with app.app_context():
        results = matching.find_matches(item_id, threshold=0.5)
    assert [result["item"].id for result in results] == candidate_ids


def test_unapproved_and_same_type_candidates_are_excluded(app):
    item_id, _ = _items(app, candidate_types=("found", "found", "lost"), candidates=[
        {"status": "pending"}, {"status": "rejected"}, {"status": "approved"},
    ])
    with app.app_context():
        assert matching.find_matches(item_id, threshold=0.0) == []


def test_legacy_capitalized_item_types_are_matched(app):
    item_id, candidate_ids = _items(app, current_type="FoUnD", candidate_types=("LoSt",))
    with app.app_context():
        results = matching.find_matches(item_id)
    assert [result["item"].id for result in results] == candidate_ids


def test_tied_candidates_are_ranked_by_item_id(app):
    item_id, candidate_ids = _items(app, candidate_types=("found", "found", "found"))
    with app.app_context():
        results = matching.find_matches(item_id, threshold=0.0)
    assert [result["item"].id for result in results] == sorted(candidate_ids)


def test_location_is_not_in_semantic_embedding_text():
    class ItemText:
        item_name = "Wallet"
        category = "Accessories"
        type = "lost"
        color = "Brown"
        description = "Leather wallet"
        location = "North Library"

    text = build_item_text(ItemText())
    assert "North Library" not in text
    assert "Leather wallet" in text
