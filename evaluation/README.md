# Matching evaluation

Run from the repository root:

```powershell
python evaluation/evaluate_matching.py
```

The runner writes `evaluation/evaluation_report.json`. Override the dataset,
report path, or ranking cutoff with `--dataset`, `--output`, and `--k`.
Classification uses the existing matcher threshold of `0.50`; the runner does
not tune it or the six production weights. It evaluates in a disposable
temporary SQLite database and does not read or alter the configured local
database. The current Sentence Transformer is used when available. If embedding
generation fails, those vectors are omitted and the report counts the failures.

## Dataset format

`test_cases.json` is a JSON array. Each row contains `lost` and `found` objects
with non-empty string `name` and `category` fields, optional string-or-null
`color`, `description`, `location`, and `image_hash` fields, and an explicit
boolean `is_match` ground-truth label. Invalid rows are reported and excluded;
existing valid rows are not altered. This file is reserved for evaluation and
must not be used to select weights or thresholds. Keep future development and
threshold-tuning examples in separate datasets.

## Metrics

Pair-level classification compares each pair's matcher score with the fixed
`0.50` threshold. Precision is TP/(TP+FP), recall is TP/(TP+FN), and F1 is
2TP/(2TP+FP+FN). The report includes TP, FP, TN, and FN. Undefined metric values
are JSON `null` when the denominator is zero.

Ranking metrics are separate from classification metrics. Labeled pair rows are
ranked globally by similarity descending; ties preserve dataset order.
Precision@K is the positive rows in the first min(K, N) positions divided by
min(K, N). Recall@K is those positive rows divided by all evaluated positive
rows. Recall@K is null when there are no positive rows.

The current data has no query-group identifiers or candidate lists. Therefore,
global pair ranking is only an exploratory ranking of the labeled pair records;
it is not per-query candidate retrieval evaluation. The existing dataset has
five pairs (three positive and two negative), which is too small and not
established as representative of real campus traffic. Reported metrics describe
only these supplied examples and do not establish real-world accuracy.

The JSON report records the dataset SHA-256, configuration, evaluated and
invalid counts, pair-level metrics, ranking metrics, per-pair outcomes, and
limitations. The metrics are reproducible for the same dataset, model/profile,
software environment, and configuration; the report generation timestamp will
differ between runs.
