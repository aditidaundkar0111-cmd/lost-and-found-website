import json

import numpy as np
import pytest

from evaluation import evaluate_matching


def test_pair_classification_metrics_and_confusion_matrix():
    metrics = evaluate_matching.calculate_classification_metrics(
        [True, True, False, False],
        [True, False, True, False],
    )
    assert metrics["confusion_matrix"] == {"tp": 1, "fp": 1, "tn": 1, "fn": 1}
    assert metrics["precision"] == pytest.approx(0.5)
    assert metrics["recall"] == pytest.approx(0.5)
    assert metrics["f1_score"] == pytest.approx(0.5)


def test_empty_and_undefined_classification_metrics():
    empty = evaluate_matching.calculate_classification_metrics([], [])
    assert empty == {
        "precision": None,
        "recall": None,
        "f1_score": None,
        "confusion_matrix": {"tp": 0, "fp": 0, "tn": 0, "fn": 0},
    }
    no_predicted_positive = evaluate_matching.calculate_classification_metrics([True, False], [False, False])
    assert no_predicted_positive["precision"] is None
    assert no_predicted_positive["recall"] == 0.0
    assert no_predicted_positive["f1_score"] == 0.0


def test_classification_metrics_reject_mismatched_or_non_boolean_inputs():
    with pytest.raises(ValueError):
        evaluate_matching.calculate_classification_metrics([True], [])
    with pytest.raises(ValueError):
        evaluate_matching.calculate_classification_metrics([1], [True])


def test_ranking_metrics_and_deterministic_tie_order():
    metrics, order = evaluate_matching.calculate_ranking_metrics(
        [True, False, True, False], [0.8, 0.8, 0.7, 0.1], k=2,
    )
    assert order == [0, 1, 2, 3]
    assert metrics["evaluated_at"] == 2
    assert metrics["positive_pairs_in_top_k"] == 1
    assert metrics["precision_at_k"] == pytest.approx(0.5)
    assert metrics["recall_at_k"] == pytest.approx(0.5)


def test_empty_ranking_and_invalid_ranking_inputs():
    metrics, order = evaluate_matching.calculate_ranking_metrics([], [], k=5)
    assert order == []
    assert metrics["precision_at_k"] is None
    assert metrics["recall_at_k"] is None
    with pytest.raises(ValueError):
        evaluate_matching.calculate_ranking_metrics([True], [float("nan")])
    with pytest.raises(ValueError):
        evaluate_matching.calculate_ranking_metrics([], [], k=0)


def test_dataset_validation_requires_explicit_labels_and_valid_fields():
    valid_record = {
        "lost": {"name": "Wallet", "category": "Accessories"},
        "found": {"name": "Wallet", "category": "Accessories"},
        "is_match": True,
    }
    valid, invalid = evaluate_matching.validate_dataset_records([
        valid_record,
        {"lost": valid_record["lost"], "found": valid_record["found"]},
        {**valid_record, "is_match": 1},
        {**valid_record, "found": {"name": "Bag", "category": None}},
        None,
    ])
    assert len(valid) == 1
    assert [entry["record_index"] for entry in invalid] == [2, 3, 4, 5]
    assert "explicit boolean" in invalid[0]["reason"]
    assert evaluate_matching.validate_dataset_records({"not": "an array"})[1][0]["record_index"] is None


def test_evaluation_report_generation_uses_existing_dataset_and_writes_json(tmp_path, monkeypatch):
    vector = np.zeros(384, dtype=np.float32)
    vector[0] = 1.0
    monkeypatch.setattr(evaluate_matching, "generate_embedding", lambda item: vector)
    output = tmp_path / "reports" / "evaluation.json"

    report = evaluate_matching.evaluate_dataset(output_path=output, k=3)

    saved = json.loads(output.read_text(encoding="utf-8"))
    assert saved == report
    assert report["dataset"]["evaluated_pairs"] == 5
    assert report["dataset"]["positive_pairs"] == 3
    assert report["dataset"]["negative_pairs"] == 2
    assert report["pair_level_classification"]["confusion_matrix"].keys() == {"tp", "fp", "tn", "fn"}
    assert report["pair_level_ranking"]["k"] == 3
    assert report["configuration"]["classification_threshold"] == 0.5
    assert "not per-query candidate retrieval" in report["pair_level_ranking"]["limitation"]


def test_empty_dataset_generates_report_with_null_metrics(tmp_path):
    dataset = tmp_path / "empty.json"
    dataset.write_text("[]", encoding="utf-8")
    report = evaluate_matching.evaluate_dataset(dataset, output_path=tmp_path / "empty-report.json")
    assert report["dataset"]["evaluated_pairs"] == 0
    assert report["dataset"]["positive_pairs"] == 0
    assert report["dataset"]["negative_pairs"] == 0
    assert report["pair_level_classification"]["precision"] is None
    assert report["pair_level_ranking"]["precision_at_k"] is None


def test_invalid_records_are_excluded_and_missing_embeddings_are_reported(tmp_path):
    records = json.loads(evaluate_matching.DEFAULT_DATASET.read_text(encoding="utf-8"))
    records.append({"lost": {"name": "unlabeled"}, "found": {"name": "item"}})
    dataset = tmp_path / "mixed.json"
    dataset.write_text(json.dumps(records), encoding="utf-8")

    def missing_embedding(_item):
        raise RuntimeError("embedding unavailable")

    report = evaluate_matching.evaluate_dataset(dataset, embedding_generator=missing_embedding)

    assert report["dataset"]["source_records"] == 6
    assert report["dataset"]["evaluated_pairs"] == 5
    assert len(report["dataset"]["invalid_records"]) == 1
    assert report["embedding_generation_failures"] == 10
    assert all("semantic" not in row["available_signals"] for row in report["pair_results"])
    assert all(row["evidence_classification"] == "Partial evidence" for row in report["pair_results"])


def test_invalid_generated_vectors_are_treated_as_missing(tmp_path):
    records = json.loads(evaluate_matching.DEFAULT_DATASET.read_text(encoding="utf-8"))[:1]
    dataset = tmp_path / "one-pair.json"
    dataset.write_text(json.dumps(records), encoding="utf-8")
    report = evaluate_matching.evaluate_dataset(
        dataset,
        embedding_generator=lambda item: np.full(384, np.nan, dtype=np.float32),
    )
    assert report["embedding_generation_failures"] == 2
    assert report["pair_results"][0]["similarity_score"] is not None
    assert "semantic" not in report["pair_results"][0]["available_signals"]
