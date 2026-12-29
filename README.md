# Campus Lost & Found

Flask application for reporting campus items, administrator verification, and AI-assisted lost/found recommendations. AI results are suggestions only; administrators make final match decisions.

## Requirements

- Python 3.11 or 3.12 recommended. The pinned Sentence Transformers/PyTorch dependency stack may not support the newest Python release immediately.
- SQLite is the default local database. MySQL is optional.

## Setup (PowerShell)

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Edit `.env` and set a long random `SECRET_KEY`. For production set `APP_ENV=production` and serve behind HTTPS; this makes a strong secret mandatory and enables secure session cookies by default. For local HTTP development, keep `SESSION_COOKIE_SECURE=false`. The default SQLite database path is `instance/lost_found.db`; startup does not create or replace the schema, so run the migration command below for a new installation.

## Database configuration

SQLite requires no additional variables. The default path is repository-local `instance/lost_found.db`. Override it with `DATABASE_URL=sqlite:///path/to/file.db` if needed.

MySQL can be configured with all of `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT`, and `DB_NAME`, or with `DATABASE_URL`. Partial `DB_*` configuration fails clearly. Credentials in the component settings are passed through SQLAlchemy's URL builder.

## Migrations and existing databases

The application no longer calls `create_all()` on import. For a new database, apply the checked-in migration:

```powershell
flask --app app db upgrade
```

For a pre-existing database, **back it up first**. If its schema exactly matches the initial migration (`b8fae49f501c`), mark only that baseline as applied, then apply later migrations:

```powershell
flask --app app db stamp b8fae49f501c
flask --app app db upgrade
```

If the existing schema differs, do not stamp or run an upgrade blindly. Compare it with the migrations, create a reviewed migration path, and test the upgrade on a copy of the database first. Step 2's migration adds `item_date` and changes existing `active` statuses to `approved`. Future schema changes use `flask --app app db migrate -m "describe change"`, review the generated migration, then `flask --app app db upgrade`.

## Start the application

```powershell
flask --app app run
```

## Core item workflows

- `/register`, `/login`, and POST `/logout` provide the account session flow.
- Signed-in users can open `/dashboard` to see their own reports. They can edit pending or rejected reports and delete only their own pending or rejected reports. Editing a rejected report sends it back to pending review.
- Reports include lost/found type, category, description, location, item date, and an optional validated image.
- Administrators approve or reject pending reports. Approved reports are public and searchable at `/browse`; pending, rejected, matched, and resolved reports are hidden from public search. Administrators can mark approved or matched items resolved.
- Browse filters are applied in SQLAlchemy queries and paginated at 12 results per page.

The embedding model is loaded on first embedding generation, not at import time. The first report that needs an embedding may take longer while the model initializes.

## Tests

```powershell
python -m pytest
```

Tests use a temporary SQLite database and temporary upload directory. They do not use the local development database or the normal upload folder.

## AI recommendation factors

The hybrid matcher combines item name, semantic text embedding, category, location, color, and image perceptual hash. Component weights are validated and normalized. The combined value is a similarity score, not a calibrated probability. No accuracy claim is made without a representative, reproducible evaluation.

Each recommendation includes a concise explanation and structured per-signal details. Available factor scores of 70% or higher are described as matching evidence, positive scores below 70% as weak evidence, and zero scores as conflicting evidence; missing or invalid signals are marked unavailable. Per-signal weighted contributions use the effective normalized weights for the available factors and reconcile with the combined similarity score. These descriptions do not change the score or the recommendation threshold. Strong evidence still requires semantic similarity plus positive location or image similarity, consistent with the matching evidence gate.

## Embedding maintenance

Embeddings are not regenerated at startup. An authenticated administrator can explicitly run `POST /api/admin/embeddings/regenerate` with a CSRF token and optional JSON fields `batch_size` (1–500, default 100) and `after_item_id` (nonnegative integer, default 0). The endpoint processes items in ID order across all lifecycle statuses and returns aggregate progress without owner names, emails, or item descriptions. `total_eligible_items` counts all item rows; the other counters describe the current batch and the stored-profile state before regeneration. Use `next_after_item_id` to continue a batch. To retry failed items from a batch, repeat that batch's original `after_item_id`; successful rows are recognized as current and skipped. The operation changes only embedding rows, and an unsuccessful generation leaves the previous row intact.
