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

## Password reset email

Password-reset links are built from `APP_BASE_URL`. Use `http://127.0.0.1:5000` for local development and the public HTTPS origin for production. Configure Gmail SMTP in `.env` with `EMAIL_ADDRESS` and `EMAIL_PASSWORD`. `EMAIL_PASSWORD` must be a Gmail App Password created for an account with 2-Step Verification enabled; do not use or commit the normal Gmail account password. SMTP uses `smtp.gmail.com:587` with STARTTLS. If credentials are absent or SMTP fails, the application does not claim email delivery and does not leave the newly generated reset token active.

The forgot-password endpoint returns the same generic response for registered and unknown addresses. Reset tokens are random, expire after 20 minutes, are stored only as SHA-256 hashes, and can be used once. Previous unused links are invalidated when another reset is requested. Tokens are placed in the email URL fragment, which is not sent in HTTP requests or ordinary access logs; the reset page moves it to the CSRF-protected POST body and removes it from the address bar. Requests are limited to five per client IP in a 15-minute window per application process. For multi-worker or multi-instance production deployments, enforce a shared rate limit at the reverse proxy or use a shared rate-limit store. Serve reset pages over HTTPS in production; their responses are marked `no-store` and `no-referrer`.

For local testing, leave SMTP unset and monkeypatch the email sender in tests; the test suite does this and uses temporary SQLite databases. To enable real delivery locally, sign in to the sending Google account, enable 2-Step Verification under Google Account Security, open App passwords, create an app password, and put that value in `EMAIL_PASSWORD` in the ignored `.env` file. Google may hide the App passwords option for managed accounts or accounts using security keys only. Never put credentials or reset links in source control or logs.

The password-reset schema is introduced by migration `e5a7c9d31f42`. Email verification is introduced by migration `f42bd67e901a`; it backfills existing users as verified and adds separate verification-token storage. Review and apply migrations using the normal database-change procedure when ready; application startup does not run them automatically.

## Email verification

New registrations remain unverified until they use the one-time verification link sent to their email. The link expires after 24 hours. Verification is submitted by a CSRF-protected POST; opening the email link alone does not consume the token. Only the SHA-256 token hash is stored. Existing users are backfilled as verified by migration `f42bd67e901a`, so the new login restriction does not lock out existing accounts. Unverified users can request another link at `/resend-verification`; unknown, already verified, and eligible addresses receive the same response. Resends are limited to five requests per IP per 15 minutes and three requests per account per hour in each application process. Deployments with multiple workers or instances should enforce shared throttling at the proxy or use a shared rate-limit store.

Verification uses the existing Gmail SMTP service and the same `EMAIL_ADDRESS` / `EMAIL_PASSWORD` environment settings described above. Delivery failures leave the account unverified; users can use the resend form later. SMTP delivery is synchronous. The visible response is generic, but differing delivery time can still reveal whether an address was eligible. Do not treat this as timing-safe account-enumeration protection. A production deployment requiring timing protection should enqueue all requests through a durable outbox/worker and return uniformly before doing account lookup or SMTP work. No in-process thread queue is used because it could lose mail on process restart. No new email provider or SMTP connection implementation is used.

## Workflow email notifications

The existing Gmail service sends HTML and plain-text notifications after item reports are committed: submission receipts go to the reporter, approval/rejection/resolution messages go to the affected report owner, and match messages go to both owners only after an administrator confirms the match. AI recommendations alone do not send email. Resolution notifies only the owner of the specific report the administrator resolved; there is no persistent confirmed-pair relationship to claim the other matched report also changed. Unverified account addresses are not used for workflow notifications. Delivery is synchronous and does not roll back committed item state. Failures are logged with a safe event category only; there is no durable retry queue. Synchronous SMTP may delay a request; a future outbox and worker would be needed for durable retries and more uniform timing.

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
