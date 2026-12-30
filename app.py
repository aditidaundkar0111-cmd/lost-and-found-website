import hmac
import os
import re
import secrets
import uuid
from datetime import date
from functools import wraps
from html import escape
from pathlib import Path

from dotenv import load_dotenv
from flask import (Blueprint, Flask, abort, current_app, jsonify, redirect,
                   render_template, request, send_from_directory, session, url_for)
from PIL import Image, ImageOps, UnidentifiedImageError
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

load_dotenv(Path(__file__).resolve().parent / ".env", override=False)

from config import Config
from database import db, migrate
from models import Item, MatchFeedback, Report, User
from services.email_service import send_email, send_password_reset_email, send_verification_email
from services.embedding_maintenance_service import DEFAULT_BATCH_SIZE, MAX_BATCH_SIZE, regenerate_embeddings
from services.item_service import create_item, delete_item, update_item, update_status
from services.matching_service import find_matches
from services.notification_service import (
    send_item_approved,
    send_item_rejected,
    send_item_resolved,
    send_item_submission_received,
    send_match_confirmed,
)
from services.password_reset_service import (
    RequestThrottle,
    create_reset_token,
    get_valid_reset_token,
    reset_user_password,
    utc_now_naive,
)
from services.email_verification_service import (
    EmailAlreadyVerified,
    RequestThrottle as VerificationRequestThrottle,
    account_throttle_key,
    create_verification_token,
    invalidate_verification_token,
    verify_email as consume_verification_token,
)
from services.user_service import create_user, get_user_by_email

bp = Blueprint("main", __name__)
ALLOWED_FORMATS = {"PNG": "png", "JPEG": "jpg", "GIF": "gif", "WEBP": "webp"}
MAX_IMAGE_DIMENSION = 6000
ITEM_TYPES = {"lost", "found"}
ITEM_STATUSES = {"pending", "approved", "rejected", "resolved", "matched"}
VERIFICATION_GENERIC_MESSAGE = (
    "If registration is available for this address, verification instructions should arrive shortly. "
    "If no email arrives, use resend verification. If you already registered and verified, try logging in."
)
VERIFICATION_RESEND_GENERIC_MESSAGE = (
    "If an unverified account exists for that address, verification instructions will arrive shortly."
)


def _json_error(message, status):
    return jsonify(success=False, message=message), status


def _json_object():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else None


def _is_api_request():
    return request.path.startswith("/api/") or request.is_json


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = get_user_by_email(session.get("user_email", "")) if session.get("user_email") else None
        if not user:
            session.clear()
            return _json_error("Authentication required", 401) if _is_api_request() else redirect(url_for("main.login"))
        return view(*args, **kwargs)
    return wrapped


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = get_user_by_email(session.get("user_email", "")) if session.get("user_email") else None
        if not user:
            session.clear()
            return _json_error("Authentication required", 401) if _is_api_request() else redirect(url_for("main.login"))
        if not user.is_admin:
            return _json_error("Administrator access required", 403) if _is_api_request() else redirect(url_for("main.home"))
        return view(*args, **kwargs)
    return wrapped


def allowed_file(filename):
    return bool(filename and "." in filename and filename.rsplit(".", 1)[1].lower() in {"png", "jpg", "jpeg", "gif", "webp"})


def save_image(file):
    """Validate and normalize image data, removing only this request's partial output."""
    if not file or not file.filename:
        return None
    if not allowed_file(file.filename):
        raise ValueError("Choose a PNG, JPEG, GIF, or WebP image.")
    filename = secure_filename(file.filename)
    if not filename:
        raise ValueError("The image filename is invalid.")
    target_name = f"{uuid.uuid4().hex}.jpg"
    folder = Path(current_app.config["UPLOAD_FOLDER"])
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / target_name
    try:
        image = Image.open(file.stream)
        if image.format not in ALLOWED_FORMATS:
            raise ValueError("The image content must be PNG, JPEG, GIF, or WebP.")
        image.verify()
        file.stream.seek(0)
        image = Image.open(file.stream)
        width, height = image.size
        if width < 1 or height < 1 or width > MAX_IMAGE_DIMENSION or height > MAX_IMAGE_DIMENSION or width * height > current_app.config["MAX_IMAGE_PIXELS"]:
            raise ValueError("The image dimensions are too large.")
        image.seek(0)
        image = ImageOps.exif_transpose(image).convert("RGB")
        image.thumbnail((800, 800))
        image.save(target, format="JPEG", quality=85, optimize=True)
        return target_name
    except (UnidentifiedImageError, OSError, SyntaxError) as exc:
        target.unlink(missing_ok=True)
        raise ValueError("The uploaded file is not a valid image.") from exc
    except Exception:
        target.unlink(missing_ok=True)
        raise


@bp.before_app_request
def protect_state_changes():
    if request.path.startswith("/static/uploads/"):
        filename = request.path.removeprefix("/static/uploads/")
        if not filename or "/" in filename or "\\" in filename or secure_filename(filename) != filename:
            abort(404)
        records = Item.query.filter_by(image=filename).all()
        if not records:
            abort(404)
        user = get_user_by_email(session.get("user_email", "")) if session.get("user_email") else None
        if not any(item.status == "approved" or (user and (item.user_id == user.id or user.is_admin)) for item in records):
            abort(404)
    if request.method in {"GET", "HEAD", "OPTIONS", "TRACE"}:
        return None
    token = request.headers.get("X-CSRFToken") or request.form.get("csrf_token")
    expected = session.get("csrf_token", "")
    if not expected or not token or not hmac.compare_digest(str(expected), str(token)):
        return _json_error("CSRF token missing or invalid", 400)
    return None


@bp.app_context_processor
def inject_csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return {"csrf_token": session["csrf_token"]}


@bp.route("/")
def home():
    approved = Item.query.filter_by(status="approved").count()
    resolved = Item.query.filter(Item.status.in_(("resolved", "matched"))).count()
    recent_items = Item.query.filter_by(status="approved").order_by(Item.reported_date.desc()).limit(3).all()
    return render_template("index.html", verified_count=approved, total_items=approved + resolved, recent_items=recent_items)


@bp.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "GET":
        return render_template("register.html")
    data = _json_object()
    if data is None:
        return _json_error("A JSON object is required.", 400)
    name, email, password = data.get("name"), data.get("email"), data.get("password")
    if not isinstance(name, str) or not isinstance(email, str) or not isinstance(password, str):
        return _json_error("Name, email, and password must be text.", 400)
    name, email = name.strip(), email.strip().lower()
    if not name or len(name) > 100 or not email or len(email) > 120 or not password:
        return _json_error("Name, email, and password are required and must fit their allowed lengths.", 400)
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        return _json_error("Invalid email format", 400)
    if len(password) < 8 or len(password) > 128:
        return _json_error("Password must be between 8 and 128 characters.", 400)
    if get_user_by_email(email):
        return jsonify(success=True, message=VERIFICATION_GENERIC_MESSAGE, verification_required=True), 202
    try:
        user = create_user(
            name=name,
            email=email,
            password=generate_password_hash(password),
            email_verified=False,
        )
    except Exception as exc:
        db.session.rollback()
        current_app.logger.warning(
            "Registration could not be completed.",
            extra={"error_type": type(exc).__name__},
        )
        return jsonify(success=True, message=VERIFICATION_GENERIC_MESSAGE, verification_required=True), 202

    user_id, recipient = user.id, user.email
    db.session.rollback()
    try:
        raw_token, record = create_verification_token(
            user_id,
            ttl_hours=current_app.config["EMAIL_VERIFICATION_TOKEN_TTL_HOURS"],
        )
        verification_url = (
            f"{current_app.config['APP_BASE_URL'].rstrip('/')}{url_for('main.verify_email')}#{raw_token}"
        )
        if not send_verification_email(
            recipient,
            verification_url,
            expiry_hours=current_app.config["EMAIL_VERIFICATION_TOKEN_TTL_HOURS"],
        ):
            invalidate_verification_token(record)
    except EmailAlreadyVerified:
        pass
    except Exception as exc:
        db.session.rollback()
        current_app.logger.warning(
            "Verification email could not be delivered.",
            extra={"error_type": type(exc).__name__},
        )
    return jsonify(success=True, message=VERIFICATION_GENERIC_MESSAGE, verification_required=True), 202


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        return render_template("login.html")
    data = _json_object()
    if data is None:
        return _json_error("A JSON object is required.", 400)
    email, password = data.get("email"), data.get("password")
    if not isinstance(email, str) or not isinstance(password, str):
        return _json_error("Email and password are required.", 400)
    email = email.strip().lower()
    user = get_user_by_email(email) if email else None
    if not user or not check_password_hash(user.password, password):
        return _json_error("Invalid credentials", 401)
    if not user.email_verified:
        return jsonify(
            success=False,
            verification_required=True,
            message="Please verify your email before logging in. You can request another verification email below.",
        ), 403
    csrf = session.get("csrf_token") or secrets.token_urlsafe(32)
    session.clear()
    session["user_email"], session["user_name"], session["is_admin"] = user.email, user.name, user.is_admin
    session["csrf_token"] = csrf
    return jsonify(success=True, message="Login successful!"), 200


PASSWORD_RESET_GENERIC_MESSAGE = (
    "If an account exists for that email, and email delivery is available, "
    "password reset instructions will arrive shortly."
)


@bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "GET":
        return render_template("forgot_password.html")

    throttle = current_app.extensions["password_reset_throttle"]
    if not throttle.allow(
        request.remote_addr,
        current_app.config["PASSWORD_RESET_RATE_LIMIT"],
        current_app.config["PASSWORD_RESET_RATE_WINDOW_SECONDS"],
    ):
        return render_template(
            "forgot_password.html",
            message="Too many password reset requests. Please try again later.",
            error=True,
        ), 429

    email = request.form.get("email", "")
    if not isinstance(email, str):
        email = ""
    email = email.strip().lower()
    if len(email) <= 120 and re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        user = get_user_by_email(email)
        if user is not None:
            record = None
            try:
                raw_token, record = create_reset_token(
                    user.id,
                    ttl_minutes=current_app.config["PASSWORD_RESET_TOKEN_TTL_MINUTES"],
                )
                base_url = current_app.config["APP_BASE_URL"].rstrip("/")
                reset_path = url_for("main.reset_password")
                delivered = send_password_reset_email(
                    user.email,
                    f"{base_url}{reset_path}#{raw_token}",
                    expiry_minutes=current_app.config["PASSWORD_RESET_TOKEN_TTL_MINUTES"],
                )
                if not delivered:
                    record.invalidated_at = utc_now_naive()
                    db.session.commit()
            except Exception as exc:
                db.session.rollback()
                current_app.logger.warning(
                    "Password reset request could not be completed.",
                    extra={"error_type": type(exc).__name__},
                )

    response = current_app.make_response(render_template(
        "forgot_password.html", message=PASSWORD_RESET_GENERIC_MESSAGE
    ))
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@bp.route("/verify-email", methods=["GET", "POST"])
def verify_email():
    if request.method == "GET":
        response = current_app.make_response(render_template(
            "verification_status.html", state="pending"
        ))
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    token = request.form.get("token", "")
    try:
        verified = consume_verification_token(token)
    except Exception as exc:
        db.session.rollback()
        current_app.logger.warning(
            "Email verification could not be completed.",
            extra={"error_type": type(exc).__name__},
        )
        response = current_app.make_response(render_template(
            "verification_status.html", state="error"
        ))
        response.status_code = 500
    else:
        response = current_app.make_response(render_template(
            "verification_status.html", state="success" if verified else "invalid"
        ))
        if not verified:
            response.status_code = 400
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@bp.route("/resend-verification", methods=["GET", "POST"])
def resend_verification():
    if request.method == "GET":
        return render_template("resend_verification.html")

    message = VERIFICATION_RESEND_GENERIC_MESSAGE
    ip_throttle = current_app.extensions["email_verification_ip_throttle"]
    account_throttle = current_app.extensions["email_verification_account_throttle"]
    if not ip_throttle.allow(
        request.remote_addr,
        current_app.config["EMAIL_VERIFICATION_IP_RATE_LIMIT"],
        current_app.config["EMAIL_VERIFICATION_IP_RATE_WINDOW_SECONDS"],
    ):
        response = current_app.make_response(render_template(
            "resend_verification.html", message=message, error=True
        ))
        response.status_code = 429
        response.headers["Cache-Control"] = "no-store"
        return response

    email = request.form.get("email", "")
    email = email.strip().lower() if isinstance(email, str) and len(email) <= 120 else ""
    account_key = account_throttle_key(email or "invalid-address")
    account_allowed = account_throttle.allow(
        account_key,
        current_app.config["EMAIL_VERIFICATION_ACCOUNT_RATE_LIMIT"],
        current_app.config["EMAIL_VERIFICATION_ACCOUNT_RATE_WINDOW_SECONDS"],
    )
    if account_allowed and re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        user = get_user_by_email(email)
        if user is not None and not user.email_verified:
            user_id, recipient = user.id, user.email
            db.session.rollback()
            record = None
            try:
                raw_token, record = create_verification_token(
                    user_id,
                    ttl_hours=current_app.config["EMAIL_VERIFICATION_TOKEN_TTL_HOURS"],
                )
                verification_url = (
                    f"{current_app.config['APP_BASE_URL'].rstrip('/')}{url_for('main.verify_email')}#{raw_token}"
                )
                if not send_verification_email(
                    recipient,
                    verification_url,
                    expiry_hours=current_app.config["EMAIL_VERIFICATION_TOKEN_TTL_HOURS"],
                ):
                    invalidate_verification_token(record)
            except EmailAlreadyVerified:
                pass
            except Exception as exc:
                db.session.rollback()
                current_app.logger.warning(
                    "Verification email could not be delivered.",
                    extra={"error_type": type(exc).__name__},
                )

    response = current_app.make_response(render_template(
        "resend_verification.html", message=message
    ))
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@bp.route("/reset-password", methods=["GET", "POST"])
def reset_password():
    if request.method == "GET":
        response = current_app.make_response(render_template(
            "reset_password.html", valid_token=True
        ))
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    token = request.form.get("token", "")
    record = get_valid_reset_token(token)
    if record is None:
        response = current_app.make_response(render_template(
            "reset_password.html",
            valid_token=False,
            message="This password reset link is invalid, expired, or already used. Request a new link to continue.",
            error=True,
        ))
        response.status_code = 400
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    password = request.form.get("password", "")
    confirmation = request.form.get("confirm_password", "")
    if not isinstance(password, str) or not isinstance(confirmation, str):
        response = current_app.make_response(render_template("reset_password.html", valid_token=True, token=token,
                                       message="Enter a valid password and confirmation.", error=True))
        response.status_code = 400
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response
    if len(password) < 8 or len(password) > 128:
        response = current_app.make_response(render_template("reset_password.html", valid_token=True, token=token,
                                       message="Password must be between 8 and 128 characters.", error=True))
        response.status_code = 400
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response
    if password != confirmation:
        response = current_app.make_response(render_template("reset_password.html", valid_token=True, token=token,
                                       message="The passwords do not match.", error=True))
        response.status_code = 400
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response
    try:
        if not reset_user_password(token, password):
            response = current_app.make_response(render_template(
                "reset_password.html", valid_token=False,
                message="This password reset link is invalid, expired, or already used. Request a new link to continue.",
                error=True,
            ))
            response.status_code = 400
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
            return response
    except Exception as exc:
        db.session.rollback()
        current_app.logger.warning(
            "Password reset could not be completed.",
            extra={"error_type": type(exc).__name__},
        )
        response = current_app.make_response(render_template(
            "reset_password.html", valid_token=False,
            message="We could not reset your password right now. Please request a new link later.",
            error=True,
        ))
        response.status_code = 500
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    response = current_app.make_response(render_template(
        "reset_password.html", valid_token=False,
        message="Password reset successful. You can now log in with your new password.",
        success=True,
    ))
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@bp.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("main.home"))


@bp.route("/browse")
def browse():
    page = request.args.get("page", default=1, type=int)
    item_type = request.args.get("type", "").strip().lower()
    category = request.args.get("category", "").strip()
    location = request.args.get("location", "").strip()
    search = request.args.get("q", "").strip()
    if page is None or page < 1:
        return _json_error("page must be a positive integer.", 400)
    if item_type and item_type not in ITEM_TYPES:
        return _json_error("type must be lost or found.", 400)
    if len(category) > 50 or len(location) > 100 or len(search) > 100:
        return _json_error("Search filters exceed the allowed length.", 400)
    query = Item.query.filter_by(status="approved")
    if item_type:
        query = query.filter(Item.type == item_type)
    if category:
        query = query.filter(Item.category == category)
    if location:
        escaped = location.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        query = query.filter(Item.location.ilike(f"%{escaped}%", escape="\\"))
    if search:
        escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        query = query.filter(db.or_(Item.item_name.ilike(pattern, escape="\\"), Item.description.ilike(pattern, escape="\\")))
    pagination = query.order_by(Item.reported_date.desc(), Item.id.desc()).paginate(page=page, per_page=12, error_out=False)
    categories = [row[0] for row in db.session.query(Item.category).filter_by(status="approved").distinct().order_by(Item.category).all()]
    return render_template("browse.html", items=pagination.items, pagination=pagination, categories=categories,
                           filters={"q": search, "type": item_type, "category": category, "location": location})


@bp.route("/dashboard")
@login_required
def user_dashboard():
    user = get_user_by_email(session["user_email"])
    items = Item.query.filter_by(user_id=user.id).order_by(Item.reported_date.desc(), Item.id.desc()).all()
    return render_template("user_dashboard.html", items=items)


@bp.route("/items/<int:item_id>")
def item_detail(item_id):
    item = db.session.get(Item, item_id)
    if not item:
        return _json_error("Item not found.", 404)
    user = get_user_by_email(session.get("user_email", "")) if session.get("user_email") else None
    if item.status != "approved" and not (user and (user.id == item.user_id or user.is_admin)):
        return _json_error("Item not found.", 404)
    return render_template("item_detail.html", item=item, can_manage=bool(user and user.id == item.user_id), is_admin=bool(user and user.is_admin))


@bp.route("/items/<int:item_id>/image")
def item_image(item_id):
    item = db.session.get(Item, item_id)
    if not item or not item.image:
        abort(404)
    user = get_user_by_email(session.get("user_email", "")) if session.get("user_email") else None
    if item.status != "approved" and not (user and (item.user_id == user.id or user.is_admin)):
        abort(404)
    response = send_from_directory(current_app.config["UPLOAD_FOLDER"], item.image, conditional=True)
    response.cache_control.private = True
    response.cache_control.no_store = True
    return response


@bp.route("/report", methods=["GET", "POST"])
@login_required
def report():
    if request.method == "GET":
        return render_template("report.html")
    data = request.form
    name, category, item_type = data.get("name", "").strip(), data.get("category", "").strip(), data.get("type", "").strip().lower()
    color, description, location = data.get("color", "").strip(), data.get("description", "").strip(), data.get("location", "").strip()
    date_value = data.get("item_date", "").strip()
    if not name or not category or not description or not location:
        return _json_error("Name, category, location, and description are required.", 400)
    if len(name) > 100 or len(category) > 50 or len(color) > 50 or len(location) > 100 or len(description) > 10000:
        return _json_error("One or more item fields exceed the allowed length.", 400)
    if item_type not in ITEM_TYPES:
        return _json_error("Type must be lost or found.", 400)
    try:
        item_date = date.fromisoformat(date_value) if date_value else date.today()
    except ValueError:
        return _json_error("Enter a valid item date.", 400)
    image_filename = None
    try:
        if request.files.get("image") and request.files["image"].filename:
            image_filename = save_image(request.files["image"])
        user = get_user_by_email(session["user_email"])
        item = create_item(user_id=user.id, item_name=name, category=category, type=item_type, color=color,
                           description=description, location=location, image=image_filename, status="pending", item_date=item_date)
    except ValueError as exc:
        if image_filename:
            (Path(current_app.config["UPLOAD_FOLDER"]) / image_filename).unlink(missing_ok=True)
        return _json_error(str(exc), 400)
    except Exception:
        db.session.rollback()
        if image_filename:
            (Path(current_app.config["UPLOAD_FOLDER"]) / image_filename).unlink(missing_ok=True)
        current_app.logger.exception("Item report creation failed")
        return _json_error("Unable to save item report.", 500)
    send_item_submission_received(user, item)
    return jsonify(success=True, message="Item reported successfully! Awaiting admin verification.", item_id=item.id), 201


@bp.route("/items/<int:item_id>/edit", methods=["GET", "POST"])
@login_required
def edit_item(item_id):
    user = get_user_by_email(session["user_email"])
    item = db.session.get(Item, item_id)
    if not item or item.user_id != user.id:
        return _json_error("Item not found.", 404)
    if item.status not in {"pending", "rejected"}:
        return _json_error("Only pending or rejected reports can be edited.", 400)
    if request.method == "GET":
        return render_template("report.html", item=item, edit_mode=True)
    data = request.form
    name, category, item_type = data.get("name", "").strip(), data.get("category", "").strip(), data.get("type", "").strip().lower()
    color, description, location = data.get("color", "").strip(), data.get("description", "").strip(), data.get("location", "").strip()
    if not name or not category or not description or not location:
        return _json_error("Name, category, location, and description are required.", 400)
    try:
        item_date = date.fromisoformat(data.get("item_date", "").strip())
    except ValueError:
        return _json_error("Enter a valid item date.", 400)
    image_filename = None
    old_image = item.image
    try:
        upload = request.files.get("image")
        if upload and upload.filename:
            image_filename = save_image(upload)
        updated = update_item(item.id, item_name=name, category=category, item_type=item_type,
                              color=color, description=description, location=location,
                              item_date=item_date, image=image_filename)
    except ValueError as exc:
        if image_filename:
            _remove_upload(image_filename)
        return _json_error(str(exc), 400)
    except Exception:
        db.session.rollback()
        if image_filename:
            _remove_upload(image_filename)
        current_app.logger.exception("Item update failed")
        return _json_error("Unable to update item report.", 500)
    if image_filename and old_image and old_image != image_filename:
        _remove_upload(old_image)
    return jsonify(success=True, message="Item updated and returned to pending review." if updated.status == "pending" else "Item updated.", item_id=item_id)


def _remove_upload(filename):
    if Item.query.filter_by(image=filename).first():
        return
    upload_dir = Path(current_app.config["UPLOAD_FOLDER"]).resolve()
    candidate = (upload_dir / filename).resolve()
    if candidate.parent == upload_dir:
        candidate.unlink(missing_ok=True)


@bp.route("/items/<int:item_id>/delete", methods=["POST"])
@login_required
def delete_own_item(item_id):
    user = get_user_by_email(session["user_email"])
    item = db.session.get(Item, item_id)
    if not item or item.user_id != user.id:
        return _json_error("Item not found.", 404)
    if item.status not in {"pending", "rejected"}:
        return _json_error("Only pending or rejected reports can be deleted.", 400)
    image = item.image
    delete_item(item_id)
    if image:
        _remove_upload(image)
    return redirect(url_for("main.user_dashboard"))


@bp.route("/api/my-items")
@login_required
def my_items():
    user = get_user_by_email(session["user_email"])
    items = Item.query.filter_by(user_id=user.id).all()
    return jsonify(success=True, items=[{"id": i.id, "name": i.item_name, "category": i.category, "type": i.type,
        "color": i.color, "description": i.description, "location": i.location, "image": i.image,
        "image_url": url_for("main.item_image", item_id=i.id) if i.image else None, "status": i.status,
        "item_date": i.item_date.isoformat() if i.item_date else None} for i in items])


@bp.route("/admin/dashboard")
@admin_required
def admin_dashboard():
    pending, verified, matched = (Item.query.filter_by(status=s).count() for s in ("pending", "approved", "matched"))
    rejected = Item.query.filter_by(status="rejected").count()
    resolved = Item.query.filter_by(status="resolved").count()
    total = MatchFeedback.query.count()
    accepted = MatchFeedback.query.filter_by(accepted=True).count()
    avg = db.session.query(db.func.avg(MatchFeedback.score)).scalar() or 0.0
    return render_template("admin_dashboard.html", pending=pending, verified=verified, matched=matched,
        total_feedback=total, accepted_feedback=accepted, rejected_feedback=total-accepted,
        avg_feedback_score=round(avg, 2), accepted_rate=round(accepted/total*100, 2) if total else 0.0,
        rejected=rejected, resolved=resolved)


@bp.route("/api/admin/matches/<int:item_id>")
@admin_required
def get_matches(item_id):
    result = []
    for match in find_matches(item_id):
        item = match["item"]
        owner = db.session.get(User, item.user_id)
        result.append({"item_id": item.id, "name": item.item_name, "category": item.category, "location": item.location,
            "image": item.image, "image_url": url_for("main.item_image", item_id=item.id) if item.image else None,
            "similarity": match["combined_score"], "score": match["combined_score"],
            "components": match["components"], "availability": match["availability"],
            "missing_signals": match["missing_signals"],
            "evidence_classification": match["evidence_classification"],
            "explanation": match["explanation"], "explanation_details": match["explanation_details"],
            "owner": {"name": owner.name if owner else None, "email": owner.email if owner else None}})
    return jsonify(success=True, item_id=item_id, matches=result)


@bp.route("/api/admin/embeddings/regenerate", methods=["POST"])
@admin_required
def regenerate_item_embeddings():
    data = _json_object()
    if data is None:
        return _json_error("A JSON object is required.", 400)
    if set(data) - {"batch_size", "after_item_id"}:
        return _json_error("Only batch_size and after_item_id are accepted.", 400)
    batch_size = data.get("batch_size", DEFAULT_BATCH_SIZE)
    after_item_id = data.get("after_item_id", 0)
    if type(batch_size) is not int or not 1 <= batch_size <= MAX_BATCH_SIZE:
        return _json_error(f"batch_size must be an integer from 1 to {MAX_BATCH_SIZE}.", 400)
    if type(after_item_id) is not int or after_item_id < 0:
        return _json_error("after_item_id must be a nonnegative integer.", 400)
    try:
        progress = regenerate_embeddings(batch_size=batch_size, after_item_id=after_item_id)
    except ValueError as exc:
        return _json_error(str(exc), 400)
    return jsonify(success=True, progress=progress)


@bp.route("/admin/items")
@admin_required
def admin_items():
    return render_template("admin_items.html", items=Item.query.all())


@bp.route("/api/admin/verify/<int:item_id>", methods=["POST"])
@admin_required
def verify_item(item_id):
    item = db.session.get(Item, item_id)
    if not item:
        return _json_error("Item not found", 404)
    if item.status != "pending":
        return _json_error("Only pending items can be verified.", 400)
    item = update_status(item_id, "approved")
    owner = db.session.get(User, item.user_id)
    send_item_approved(owner, item)
    return jsonify(success=True, message="Item verified and published.", item_id=item_id)


@bp.route("/api/admin/reject/<int:item_id>", methods=["POST"])
@admin_required
def reject_item(item_id):
    item = db.session.get(Item, item_id)
    if not item:
        return _json_error("Item not found", 404)
    if item.status != "pending":
        return _json_error("Only pending items can be rejected.", 400)
    item = update_status(item_id, "rejected")
    owner = db.session.get(User, item.user_id)
    send_item_rejected(owner, item)
    return jsonify(success=True, message="Item rejected.", item_id=item_id)


@bp.route("/api/admin/resolve/<int:item_id>", methods=["POST"])
@admin_required
def resolve_item(item_id):
    item = db.session.get(Item, item_id)
    if not item:
        return _json_error("Item not found.", 404)
    if item.status not in {"approved", "matched"}:
        return _json_error("Only approved or matched items can be resolved.", 400)
    item = update_status(item_id, "resolved")
    owner = db.session.get(User, item.user_id)
    send_item_resolved(owner, item)
    return jsonify(success=True, message="Item marked resolved.", item_id=item_id)


@bp.route("/api/admin/confirm-match/<int:item_id>/<int:match_id>", methods=["POST"])
@admin_required
def confirm_match(item_id, match_id):
    item_a, item_b = db.session.get(Item, item_id), db.session.get(Item, match_id)
    if not item_a or not item_b:
        return _json_error("One or both items not found.", 404)
    item_a_type = (item_a.type or "").strip().casefold()
    item_b_type = (item_b.type or "").strip().casefold()
    if item_a.id == item_b.id or {item_a_type, item_b_type} != ITEM_TYPES:
        return _json_error("A match must contain one lost item and one found item.", 400)
    if item_a.status != "approved" or item_b.status != "approved":
        return _json_error("Only verified items can be matched.", 400)
    item_a.status = item_b.status = "matched"
    db.session.commit()
    user_a, user_b = db.session.get(User, item_a.user_id), db.session.get(User, item_b.user_id)
    send_match_confirmed(user_a, item_a, item_b)
    if user_b is None or user_a is None or user_b.id != user_a.id:
        send_match_confirmed(user_b, item_b, item_a)
    return jsonify(success=True, message="Match confirmed and notification attempted.", item_id=item_id, match_id=match_id)


@bp.route("/api/admin/feedback", methods=["POST"])
@admin_required
def admin_feedback():
    data = _json_object()
    if data is None:
        return _json_error("A JSON object is required.", 400)
    item_id, match_id = data.get("item_id"), data.get("match_id")
    accepted = data.get("accepted")
    reason, score = data.get("reason", ""), data.get("score")
    if type(item_id) is not int or type(match_id) is not int or item_id <= 0 or match_id <= 0 or item_id == match_id:
        return _json_error("Distinct positive item_id and match_id integers are required.", 400)
    if type(accepted) is not bool:
        return _json_error("accepted must be a boolean.", 400)
    if not isinstance(reason, str) or len(reason) > 255:
        return _json_error("reason must be text no longer than 255 characters.", 400)
    if score is not None and (type(score) not in (int, float) or not 0 <= score <= 100):
        return _json_error("score must be a number between 0 and 100.", 400)
    if not db.session.get(Item, item_id) or not db.session.get(Item, match_id):
        return _json_error("One or both items not found.", 404)
    db.session.add(MatchFeedback(item_a_id=item_id, item_b_id=match_id, admin_email=session["user_email"], accepted=accepted, score=score, reason=reason.strip()))
    db.session.commit()
    return jsonify(success=True, message="Feedback recorded")


@bp.route("/contact", methods=["GET", "POST"])
def contact():
    if request.method == "GET": return render_template("contact.html")
    data = _json_object()
    if data is None:
        return _json_error("A JSON object is required.", 400)
    values = {key: data.get(key, "").strip() if isinstance(data.get(key, ""), str) else "" for key in ("name", "email", "subject", "message")}
    name, email, subject, message_text = (values[key] for key in ("name", "email", "subject", "message"))
    if not all((name, email, subject, message_text)) or len(name) > 100 or len(email) > 120 or len(subject) > 255 or len(message_text) > 10000 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        return _json_error("Please provide valid contact details within the allowed lengths.", 400)
    db.session.add(Report(name=name, email=email, subject=subject, message=message_text))
    db.session.commit()
    send_email(email, "We Received Your Message", f"<h2>We Received Your Message</h2><p>Hi {escape(name)},</p><p>Thank you for contacting us about: <strong>{escape(subject)}</strong></p>")
    return jsonify(success=True, message="Message sent! We will contact you soon.")


def create_app(test_config=None):
    app = Flask(__name__, instance_relative_config=True)
    os.makedirs(app.instance_path, exist_ok=True)
    config = Config.from_environment()
    app.config.from_object(config)
    if test_config:
        app.config.update(test_config)
    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
    db.init_app(app)
    migrate.init_app(app, db)
    app.extensions["password_reset_throttle"] = RequestThrottle()
    app.extensions["email_verification_ip_throttle"] = VerificationRequestThrottle()
    app.extensions["email_verification_account_throttle"] = VerificationRequestThrottle()
    app.register_blueprint(bp)
    return app


app = create_app()

if __name__ == "__main__":
    app.run(debug=os.getenv("FLASK_DEBUG", "false").lower() == "true", port=5000)
