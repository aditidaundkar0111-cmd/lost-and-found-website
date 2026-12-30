import os
from pathlib import Path
from urllib.parse import urlparse
from sqlalchemy.engine import URL


BASE_DIR = Path(__file__).resolve().parent


class Config:
    SECRET_KEY = os.getenv("SECRET_KEY")
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_DATABASE_URI = os.getenv(
        "DATABASE_URL", f"sqlite:///{(BASE_DIR / 'instance' / 'lost_found.db').as_posix()}"
    )
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = os.getenv("SESSION_COOKIE_SECURE", "false").lower() == "true"
    MAX_CONTENT_LENGTH = 5 * 1024 * 1024
    MAX_IMAGE_PIXELS = 20_000_000
    UPLOAD_FOLDER = str(BASE_DIR / "static" / "uploads")
    SQLALCHEMY_ENGINE_OPTIONS = {}
    APP_BASE_URL = os.getenv("APP_BASE_URL", "http://127.0.0.1:5000").rstrip("/")
    PASSWORD_RESET_TOKEN_TTL_MINUTES = 20
    PASSWORD_RESET_RATE_LIMIT = 5
    PASSWORD_RESET_RATE_WINDOW_SECONDS = 900
    EMAIL_VERIFICATION_TOKEN_TTL_HOURS = 24
    EMAIL_VERIFICATION_IP_RATE_LIMIT = 5
    EMAIL_VERIFICATION_IP_RATE_WINDOW_SECONDS = 900
    EMAIL_VERIFICATION_ACCOUNT_RATE_LIMIT = 3
    EMAIL_VERIFICATION_ACCOUNT_RATE_WINDOW_SECONDS = 3600

    @classmethod
    def from_environment(cls):
        """Build deployment configuration without exposing credentials in errors."""
        mysql_values = [os.getenv(key) for key in ("DB_USER", "DB_PASSWORD", "DB_HOST", "DB_PORT", "DB_NAME")]
        if any(mysql_values):
            if not all(mysql_values):
                raise RuntimeError("MySQL requires DB_USER, DB_PASSWORD, DB_HOST, DB_PORT, and DB_NAME.")
            user, password, host, port, name = mysql_values
            try:
                port = int(port)
            except ValueError as exc:
                raise RuntimeError("DB_PORT must be a valid integer.") from exc
            if not 1 <= port <= 65535:
                raise RuntimeError("DB_PORT must be between 1 and 65535.")
            cls.SQLALCHEMY_DATABASE_URI = URL.create(
                "mysql+pymysql", username=user, password=password,
                host=host, port=port, database=name
            )
        elif os.getenv("DATABASE_URL"):
            cls.SQLALCHEMY_DATABASE_URI = os.environ["DATABASE_URL"]
        else:
            cls.SQLALCHEMY_DATABASE_URI = f"sqlite:///{(BASE_DIR / 'instance' / 'lost_found.db').as_posix()}"

        production = (os.getenv("APP_ENV", "").lower() == "production"
                      or os.getenv("FLASK_ENV", "").lower() == "production"
                      or os.getenv("FLASK_DEBUG", "").lower() in {"0", "false"})
        base_url = os.getenv("APP_BASE_URL", "http://127.0.0.1:5000").rstrip("/")
        parsed_base_url = urlparse(base_url)
        if (parsed_base_url.scheme not in {"http", "https"} or not parsed_base_url.netloc
                or parsed_base_url.path or parsed_base_url.query or parsed_base_url.fragment):
            raise RuntimeError("APP_BASE_URL must be an HTTP or HTTPS origin without a path.")
        if production and parsed_base_url.scheme != "https":
            raise RuntimeError("APP_BASE_URL must use HTTPS in production.")
        cls.APP_BASE_URL = base_url
        secret = os.getenv("SECRET_KEY")
        if production and (not secret or len(secret) < 32 or secret in {"dev_secret", "local-development-only-change-me", "your_secret_key_here"}):
            raise RuntimeError("SECRET_KEY must contain at least 32 characters in production.")
        cls.SECRET_KEY = secret or "local-development-only-change-me"
        cls.SESSION_COOKIE_SECURE = production or os.getenv("SESSION_COOKIE_SECURE", "false").lower() == "true"
        return cls
