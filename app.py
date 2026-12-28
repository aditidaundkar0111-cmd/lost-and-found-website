import hmac
import os
import re
import secrets
import uuid
from functools import wraps
from html import escape
from pathlib import Path

from dotenv import load_dotenv
from flask import (Blueprint, Flask, current_app, jsonify, redirect,
                   render_template, request, session, url_for)
from PIL import Image, ImageOps, UnidentifiedImageError
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

load_dotenv(Path(__file__).resolve().parent / ".env", override=False)

from config import Config
from database import db, migrate
from models import Item, MatchFeedback, Report, User
from services.email_service import send_email
from services.item_service import create_item, delete_item
from services.matching_service import find_matches
from services.user_service import create_user, get_user_by_email

bp = Blueprint("main", __name__)
ALLOWED_FORMATS = {"PNG": "png", "JPEG": "jpg", "GIF": "gif", "WEBP": "webp"}
MAX_IMAGE_DIMENSION = 6000
ITEM_TYPES = {"lost", "found"}
ITEM_STATUSES = {"pending", "active", "matched"}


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
    verified = Item.query.filter_by(status="active").count()
    matched = Item.query.filter_by(status="matched").count()
    return render_template("index.html", verified_count=verified, total_items=verified + matched)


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
        return _json_error("Email already registered", 400)
    try:
        create_user(name=name, email=email, password=generate_password_hash(password))
    except Exception:
        db.session.rollback()
        return _json_error("Unable to create account.", 400)
    return jsonify(success=True, message="Registration successful!"), 201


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
    csrf = session.get("csrf_token") or secrets.token_urlsafe(32)
    session.clear()
    session["user_email"], session["user_name"], session["is_admin"] = user.email, user.name, user.is_admin
    session["csrf_token"] = csrf
    return jsonify(success=True, message="Login successful!"), 200


@bp.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("main.home"))


@bp.route("/browse")
def browse():
    return render_template("browse.html", items=Item.query.filter_by(status="active").all())


@bp.route("/report", methods=["GET", "POST"])
@login_required
def report():
    if request.method == "GET":
        return render_template("report.html")
    data = request.form
    name, category, item_type = data.get("name", "").strip(), data.get("category", "").strip(), data.get("type", "").strip().lower()
    color, description, location = data.get("color", "").strip(), data.get("description", "").strip(), data.get("location", "").strip()
    if not name or not category or not description or not location:
        return _json_error("Name, category, location, and description are required.", 400)
    if len(name) > 100 or len(category) > 50 or len(color) > 50 or len(location) > 100 or len(description) > 10000:
        return _json_error("One or more item fields exceed the allowed length.", 400)
    if item_type not in ITEM_TYPES:
        return _json_error("Type must be lost or found.", 400)
    image_filename = None
    try:
        if request.files.get("image") and request.files["image"].filename:
            image_filename = save_image(request.files["image"])
        user = get_user_by_email(session["user_email"])
        item = create_item(user_id=user.id, item_name=name, category=category, type=item_type, color=color,
                           description=description, location=location, image=image_filename, status="pending")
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
    return jsonify(success=True, message="Item reported successfully! Awaiting admin verification.", item_id=item.id), 201


@bp.route("/api/my-items")
@login_required
def my_items():
    user = get_user_by_email(session["user_email"])
    items = Item.query.filter_by(user_id=user.id).all()
    return jsonify(success=True, items=[{"id": i.id, "name": i.item_name, "category": i.category, "type": i.type,
        "color": i.color, "description": i.description, "location": i.location, "image": i.image, "status": i.status} for i in items])


@bp.route("/admin/dashboard")
@admin_required
def admin_dashboard():
    pending, verified, matched = (Item.query.filter_by(status=s).count() for s in ("pending", "active", "matched"))
    total = MatchFeedback.query.count()
    accepted = MatchFeedback.query.filter_by(accepted=True).count()
    avg = db.session.query(db.func.avg(MatchFeedback.score)).scalar() or 0.0
    return render_template("admin_dashboard.html", pending=pending, verified=verified, matched=matched,
        total_feedback=total, accepted_feedback=accepted, rejected_feedback=total-accepted,
        avg_feedback_score=round(avg, 2), accepted_rate=round(accepted/total*100, 2) if total else 0.0)


@bp.route("/api/admin/matches/<int:item_id>")
@admin_required
def get_matches(item_id):
    result = []
    for match in find_matches(item_id):
        item = match["item"]
        owner = db.session.get(User, item.user_id)
        result.append({"item_id": item.id, "name": item.item_name, "category": item.category, "location": item.location,
            "image": item.image, "similarity": match["combined_score"], "score": match["combined_score"],
            "components": match["components"], "explanation": match["explanation"],
            "owner": {"name": owner.name if owner else None, "email": owner.email if owner else None}})
    return jsonify(success=True, item_id=item_id, matches=result)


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
    item.status = "active"
    db.session.commit()
    return jsonify(success=True, message="Item verified and published.", item_id=item_id)


@bp.route("/api/admin/reject/<int:item_id>", methods=["POST"])
@admin_required
def reject_item(item_id):
    item = db.session.get(Item, item_id)
    if not item:
        return _json_error("Item not found", 404)
    image = item.image
    delete_item(item_id)
    if image:
        (Path(current_app.config["UPLOAD_FOLDER"]) / image).unlink(missing_ok=True)
    return jsonify(success=True, message="Item rejected and removed.", item_id=item_id)


@bp.route("/api/admin/confirm-match/<int:item_id>/<int:match_id>", methods=["POST"])
@admin_required
def confirm_match(item_id, match_id):
    item_a, item_b = db.session.get(Item, item_id), db.session.get(Item, match_id)
    if not item_a or not item_b:
        return _json_error("One or both items not found.", 404)
    if item_a.id == item_b.id or {item_a.type, item_b.type} != ITEM_TYPES:
        return _json_error("A match must contain one lost item and one found item.", 400)
    if item_a.status != "active" or item_b.status != "active":
        return _json_error("Only verified items can be matched.", 400)
    item_a.status = item_b.status = "matched"
    db.session.commit()
    try:
        user_a, user_b = db.session.get(User, item_a.user_id), db.session.get(User, item_b.user_id)
        def message(user, own, other):
            return (f"<h2>Possible Match Found</h2><p>Hi {escape(user.name if user else 'User')},</p>"
                f"<p>We found a potential match for <strong>{escape(own.item_name)}</strong>.</p>"
                f"<p>Matched with: <strong>{escape(other.item_name)}</strong> (Location: {escape(other.location or '')})</p>")
        if user_a and user_a.email: send_email(user_a.email, "We found a possible match for your item", message(user_a, item_a, item_b))
        if user_b and user_b.email: send_email(user_b.email, "We found a possible match for your item", message(user_b, item_b, item_a))
    except Exception:
        current_app.logger.exception("Match notification failed")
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
    app.register_blueprint(bp)
    return app


app = create_app()

if __name__ == "__main__":
    app.run(debug=os.getenv("FLASK_DEBUG", "false").lower() == "true", port=5000)
