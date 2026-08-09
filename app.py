from flask import Flask, render_template, request, jsonify, session, redirect, url_for
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from functools import wraps
import os
import uuid
import re
from PIL import Image
from dotenv import load_dotenv
from pathlib import Path
from config import Config
from database import db
from models import User,Item,Report,MatchFeedback
from services.user_service import get_user_by_email, create_user
from services.item_service import create_item
from services.matching_service import find_matches
from services.email_service import send_email

env_path = Path(__file__).resolve().parent / ".env"
load_dotenv(dotenv_path=env_path, override=True)

app = Flask(__name__)
app.config.from_object(Config)
# print("Database URI:")
# print(app.config["SQLALCHEMY_DATABASE_URI"])
db.init_app(app)

app.secret_key = app.config["SECRET_KEY"]

# Upload configuration
UPLOAD_FOLDER = 'static/uploads'
ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}
MAX_FILE_SIZE = 5 * 1024 * 1024  # 5MB

os.makedirs(UPLOAD_FOLDER, exist_ok=True)
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
app.config['MAX_CONTENT_LENGTH'] = MAX_FILE_SIZE

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

def save_image(file):
    if file and file.filename and allowed_file(file.filename):
        filename = secure_filename(file.filename)
        filename = f"{uuid.uuid4().hex}_{filename}"
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        
        try:
            file.save(filepath)
            # Compress image
            img = Image.open(filepath)
            img.thumbnail((800, 800))
            img.save(filepath, quality=85, optimize=True)
            return filename
        except:
            return None
    return None

def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_email' not in session:
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function

def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_email' not in session:
            return redirect(url_for('login'))

        user = get_user_by_email(session['user_email'])

        if not user or not user.is_admin:
            return redirect(url_for('home'))
        return f(*args, **kwargs)
    return decorated_function

# Routes
@app.route('/')
def home():
    verified_count = Item.query.filter_by(status="active").count()
    matched_count = Item.query.filter_by(status="matched").count()
    total_items = verified_count + matched_count
    return render_template('index.html', verified_count=verified_count, total_items=total_items)

@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        email = data.get('email', '').strip().lower()
        password = data.get('password', '')
        name = data.get('name', '').strip()
        if len(password) < 6:
            return jsonify({'success': False, 'message': 'Password too short'}), 400
        if not email or not password or not name:
            return jsonify({'success': False, 'message': 'All fields required'}), 400
        if not re.match(r'^[^\s@]+@[^\s@]+\.[^\s@]+$', email):
            return jsonify({'success': False, 'message': 'Invalid email format'}), 400
        existing_user = get_user_by_email(email)

        if existing_user:
            return jsonify({'success': False, 'message': 'Email already registered'}), 400
        hashed_password = generate_password_hash(password)

        create_user(
            name=name,
            email=email,
            password=hashed_password
        )
        return jsonify({'success': True, 'message': 'Registration successful!'}), 201
    return render_template('register.html')

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        email = data.get('email', '').strip().lower()
        password = data.get('password', '')
        if not email or not password:
            return jsonify({'success': False, 'message': 'Email and password required'}), 400
        user = get_user_by_email(email)
        
        # Check users
        if user and check_password_hash(user.password, password):
            session['user_email'] = email
            session['user_name'] = user.name
            session['is_admin'] = user.is_admin
            return jsonify({'success': True, 'message': 'Login successful!'}), 200
        
        return jsonify({'success': False, 'message': 'Invalid credentials'}), 401
    return render_template('login.html')

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('home'))

@app.route('/browse')
def browse():
    items = Item.query.filter_by(status="active").all()
    return render_template('browse.html', items=items)

@app.route('/report', methods=['GET', 'POST'])
@login_required
def report():
    if request.method == 'POST':
        data = request.form   
        required_fields = ['name', 'category', 'type', 'location', 'description']
        if not all(data.get(field) for field in required_fields):
            return jsonify({'success': False, 'message': 'All fields required'}), 400
        
        # Handle image upload
        image_filename = None
        if 'image' in request.files:
            image_filename = save_image(request.files['image'])

        # Get current logged-in user
        user = get_user_by_email(session['user_email'])

        if not user:
            return jsonify({
                'success': False,
                'message': 'User not found.'
            }), 404

        # Save item in MySQL
        item = create_item(
            user_id=user.id,
            item_name=data.get('name'),
            category=data.get('category'),
            type=data.get('type'),
            color=data.get('color', ''),
            description=data.get('description'),
            location=data.get('location'),
            image=image_filename,
            status='pending'
        )

        return jsonify({
            'success': True,
            'message': 'Item reported successfully! Awaiting admin verification.',
            'item_id': item.id
        }), 201
    return render_template('report.html')

@app.route('/api/my-items')
@login_required
def my_items():
    user = get_user_by_email(session["user_email"])
    if not user:
        return jsonify({
            "success": False,
            "message": "User not found."
        }), 404
    items = Item.query.filter_by(
        user_id=user.id
    ).all()
    return jsonify({
        "success": True,
        "items": [
            {
                "id": item.id,
                "name": item.item_name,
                "category": item.category,
                "type": item.type,
                "color": item.color,
                "description": item.description,
                "location": item.location,
                "image": item.image,
                "status": item.status
            }
            for item in items
        ]
    }), 200   

@app.route('/admin/dashboard')
@admin_required
def admin_dashboard():
    pending = Item.query.filter_by(status="pending").count()
    verified = Item.query.filter_by(status="active").count()
    matched = Item.query.filter_by(status="matched").count()

    total_feedback = MatchFeedback.query.count()
    accepted_feedback = MatchFeedback.query.filter_by(accepted=True).count()
    rejected_feedback = total_feedback - accepted_feedback
    avg_feedback_score = MatchFeedback.query.with_entities(
        db.func.avg(MatchFeedback.score)
    ).scalar() or 0.0

    accepted_rate = round((accepted_feedback / total_feedback * 100), 2) if total_feedback else 0.0

    return render_template(
        'admin_dashboard.html',
        pending=pending,
        verified=verified,
        matched=matched,
        total_feedback=total_feedback,
        accepted_feedback=accepted_feedback,
        rejected_feedback=rejected_feedback,
        avg_feedback_score=round(avg_feedback_score, 2),
        accepted_rate=accepted_rate
    )

@app.route("/api/admin/matches/<int:item_id>")
@admin_required
def get_matches(item_id):
    matches = find_matches(item_id)

    result = []

    for match in matches:
        itm = match['item']
        owner = db.session.get(User, itm.user_id)
        result.append({
            'item_id': itm.id,
            'name': itm.item_name,
            'category': itm.category,
            'location': itm.location,
            'image': itm.image,
            'score': match.get('combined_score'),
            'components': match.get('components'),
            'explanation': match.get('explanation'),
            'owner': {
                'name': owner.name if owner else None,
                'email': owner.email if owner else None
            }
        })

    return jsonify({
        "success": True,
        "item_id": item_id,
        "matches": result
    }), 200

@app.route('/admin/items')
@admin_required
def admin_items():
    items = Item.query.all()

    return render_template(
        "admin_items.html",
        items=items
    )

@app.route('/api/admin/verify/<int:item_id>', methods=['POST'])
@admin_required
def verify_item(item_id):
    item = db.session.get(Item, item_id)
    if not item:
        return jsonify({"success": False, "message": "Item not found"}), 404
    item.status = "active"
    db.session.commit()
    return jsonify({
        "success": True,
        "message": "Item verified and published.",
        "item_id": item_id
    }), 200     

@app.route('/api/admin/reject/<int:item_id>', methods=['POST'])
@admin_required
def reject_item(item_id):
    item = db.session.get(Item, item_id)
    if not item:
        return jsonify({"success": False, "message": "Item not found"}), 404
    db.session.delete(item)
    db.session.commit()
    return jsonify({
        "success": True,
        "message": "Item rejected and removed.",
        "item_id": item_id
    }),200

@app.route('/api/admin/confirm-match/<int:item_id>/<int:match_id>', methods=['POST'])
@admin_required
def confirm_match(item_id, match_id):
    item_a = db.session.get(Item, item_id)
    item_b = db.session.get(Item, match_id)

    if not item_a or not item_b:
        return jsonify({"success": False, "message": "One or both items not found."}), 404

    if item_a.id == item_b.id:
        return jsonify({
            "success": False,
            "message": "An item cannot be matched with itself."
        }), 400

    # Mark both items as matched
    if item_a.type == item_b.type:
        return jsonify({
            "success": False,
            "message": "A match must contain one lost item and one found item."
        }), 400
    
    if item_a.status != "active" or item_b.status != "active":
        return jsonify({
            "success": False,
            "message": "Only verified items can be matched."
        }), 400

    item_a.status = "matched"
    item_b.status = "matched"

    db.session.commit()

    # Send emails to both users (best-effort)
    try:
        user_a = db.session.get(User, item_a.user_id)
        user_b = db.session.get(User, item_b.user_id)

        subject = "We found a possible match for your item"

        msg_a = f"""
        <h2>Possible Match Found</h2>
        <p>Hi {user_a.name if user_a else 'User'},</p>
        <p>We found a potential match for your reported item <strong>{item_a.item_name}</strong>.</p>
        <p>Matched with: <strong>{item_b.item_name}</strong> (Location: {item_b.location})</p>
        <p>If this is correct, please coordinate to retrieve the item.</p>
        <p>Best regards,<br>Lost &amp; Found Team</p>
        """

        msg_b = f"""
        <h2>Possible Match Found</h2>
        <p>Hi {user_b.name if user_b else 'User'},</p>
        <p>We found a potential match for your reported item <strong>{item_b.item_name}</strong>.</p>
        <p>Matched with: <strong>{item_a.item_name}</strong> (Location: {item_a.location})</p>
        <p>If this is correct, please coordinate to return the item to its owner.</p>
        <p>Best regards,<br>Lost &amp; Found Team</p>
        """

        if user_a and user_a.email:
            send_email(user_a.email, subject, msg_a)
        if user_b and user_b.email:
            send_email(user_b.email, subject, msg_b)
    except Exception as e:
        print('Error sending match emails:', e)

    return jsonify({"success": True,
                    "message": "Match confirmed and users notified.",
                    "item_id": item_id,
                    "match_id": match_id
    }),200


@app.route('/api/admin/feedback', methods=['POST'])
@admin_required
def admin_feedback():

    data = request.get_json(silent=True) or {}

    item_id = data.get('item_id')
    match_id = data.get('match_id')

    accepted_value = data.get('accepted')

    if isinstance(accepted_value, str):
        accepted = accepted_value.lower() == 'true'
    else:
        accepted = bool(accepted_value)

    reason = data.get('reason', '')
    score = data.get('score')

    if not item_id or not match_id:
        return jsonify({
            'success': False,
            'message': 'item_id and match_id required'
        }), 400

    if score is not None:
        try:
            score = float(score)

            if score < 0 or score > 100:
                return jsonify({
                    'success': False,
                    'message': 'Score must be between 0 and 100.'
                }), 400

        except (TypeError, ValueError):
            return jsonify({
                'success': False,
                'message': 'Invalid match score.'
            }), 400

    fb = MatchFeedback(
        item_a_id=item_id,
        item_b_id=match_id,
        admin_email=session.get('user_email'),
        accepted=accepted,
        score=score,
        reason=reason
    )

    db.session.add(fb)
    db.session.commit()

    return jsonify({
        'success': True,
        'message': 'Feedback recorded'
    }), 200

@app.route('/contact', methods=['GET', 'POST'])
def contact():
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}   
        name = data.get('name', '').strip()
        email = data.get('email', '').strip().lower()
        subject = data.get('subject', '').strip()
        message = data.get('message', '').strip()       
        if not all([name, email, subject, message]):
            return jsonify({'success': False, 'message': 'All fields required'}), 400        
        report = Report(
            name=name,
            email=email,
            subject=subject,
            message=message
        )
        db.session.add(report)
        db.session.commit()        
        
        # Send confirmation to user
        response_message = f"""
        <h2>We Received Your Message</h2>
        <p>Hi {name},</p>
        <p>Thank you for contacting us about: <strong>{subject}</strong></p>
        <p>We will review your message and get back to you shortly.</p>
        <p>Best regards,<br>Lost & Found Team</p>
        """
        send_email(email, "We Received Your Message", response_message)        
        return jsonify({'success': True, 'message': 'Message sent! We will contact you soon.'}), 200   
    return render_template('contact.html')

with app.app_context():
    try:
        db.create_all()          # Create all tables
        print("✅ Tables created successfully!")
    except Exception as e:
        print("❌ Error:", e)

if __name__ == '__main__':
    app.run(debug=True, port=5000)