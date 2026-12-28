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

Edit `.env` and set a long random `SECRET_KEY`. For production set `APP_ENV=production` and serve behind HTTPS; this makes a strong secret mandatory and enables secure session cookies by default. For local HTTP development, keep `SESSION_COOKIE_SECURE=false`. The default database is created at `instance/lost_found.db`; no database file is replaced or deleted by startup.

## Database configuration

SQLite requires no additional variables. The default path is repository-local `instance/lost_found.db`. Override it with `DATABASE_URL=sqlite:///path/to/file.db` if needed.

MySQL can be configured with all of `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT`, and `DB_NAME`, or with `DATABASE_URL`. Partial `DB_*` configuration fails clearly. Credentials in the component settings are passed through SQLAlchemy's URL builder.

## Migrations and existing databases

The application no longer calls `create_all()` on import. For a new database, apply the checked-in migration:

```powershell
flask --app app db upgrade
```

For a pre-existing database, **back it up first**. If its schema is already exactly the schema represented by the initial migration, mark that baseline as applied without changing tables or records:

```powershell
flask --app app db stamp head
```

If the existing schema differs, do not stamp or run an upgrade blindly. Compare it with the migration, create a reviewed migration path, and test the upgrade on a copy of the database first. Future schema changes use `flask --app app db migrate -m "describe change"`, review the generated migration, then `flask --app app db upgrade`.

## Start the application

```powershell
flask --app app run
```

The embedding model is loaded on first embedding generation, not at import time. The first report that needs an embedding may take longer while the model initializes.

## Tests

```powershell
python -m pytest
```

Tests use a temporary SQLite database and temporary upload directory. They do not use the local development database or the normal upload folder.

## AI recommendation factors

The hybrid matcher combines item name, semantic text embedding, category, location, color, and image perceptual hash. Component weights are validated and normalized. The combined value is a similarity score, not a calibrated probability. No accuracy claim is made without a representative, reproducible evaluation.
