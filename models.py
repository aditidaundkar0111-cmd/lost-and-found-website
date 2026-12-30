from database import db
from datetime import date, datetime
from sqlalchemy import Index


class User(db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)

    name = db.Column(
        db.String(100),
        nullable=False
    )


    email = db.Column(
        db.String(120),
        unique=True,
        nullable=False
    )

    password = db.Column(
        db.String(255),
        nullable=False
    )

    # Admin role
    is_admin = db.Column(
        db.Boolean,
        default=False,
        nullable=False
    )

    email_verified = db.Column(
        db.Boolean,
        nullable=False,
        default=False,
        server_default=db.false(),
    )

    created_at = db.Column(
        db.DateTime,
        default=datetime.utcnow
    )


class PasswordResetToken(db.Model):
    __tablename__ = "password_reset_tokens"
    __table_args__ = (Index("ix_password_reset_tokens_user_id", "user_id"),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    token_hash = db.Column(db.String(64), nullable=False, unique=True)
    created_at = db.Column(db.DateTime, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    used_at = db.Column(db.DateTime, nullable=True)
    invalidated_at = db.Column(db.DateTime, nullable=True)

    user = db.relationship("User", backref=db.backref("password_reset_tokens", lazy=True))


class EmailVerificationToken(db.Model):
    __tablename__ = "email_verification_tokens"
    __table_args__ = (Index("ix_email_verification_tokens_user_id", "user_id"),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    token_hash = db.Column(db.String(64), nullable=False, unique=True)
    created_at = db.Column(db.DateTime, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    used_at = db.Column(db.DateTime, nullable=True)
    invalidated_at = db.Column(db.DateTime, nullable=True)

    user = db.relationship("User", backref=db.backref("email_verification_tokens", lazy=True))


class Item(db.Model):
    __tablename__ = "items"
    __table_args__ = (Index("ix_items_status_type", "status", "type"),)

    id = db.Column(
        db.Integer,
        primary_key=True
    )

    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id"),
        nullable=False
    )

    item_name = db.Column(
        db.String(100),
        nullable=False
    )

    category = db.Column(
        db.String(50),
        nullable=False
    )

    type = db.Column(
        db.String(20),
        nullable=False
    )

    color = db.Column(
        db.String(50)
    )

    description = db.Column(
        db.Text
    )

    location = db.Column(
        db.String(100)
    )

    image = db.Column(
        db.String(255)
    )

    image_hash = db.Column(
        db.String(64)
    )

    status = db.Column(
        db.String(20),
        default="pending"
    )

    item_date = db.Column(
        db.Date,
        nullable=True,
        default=date.today
    )

    reported_date = db.Column(
        db.DateTime,
        default=datetime.utcnow
    )


class Report(db.Model):
    __tablename__ = "reports"

    id = db.Column(
        db.Integer,
        primary_key=True
    )

    name = db.Column(
        db.String(100)
    )

    email = db.Column(
        db.String(120)
    )

    subject = db.Column(
        db.String(255)
    )

    message = db.Column(
        db.Text
    )

    created_at = db.Column(
        db.DateTime,
        default=datetime.utcnow
    )


class ItemEmbedding(db.Model):
    __tablename__ = "item_embeddings"

    id = db.Column(
        db.Integer,
        primary_key=True
    )

    item_id = db.Column(
        db.Integer,
        db.ForeignKey("items.id"),
        nullable=False,
        unique=True
    )

    embedding = db.Column(
        db.LargeBinary,
        nullable=False
    )

    model_name = db.Column(
        db.String(100),
        nullable=False,
        default="all-MiniLM-L6-v2"
    )

    created_at = db.Column(
        db.DateTime,
        default=datetime.utcnow
    )

    item = db.relationship(
        "Item",
        backref=db.backref(
            "embedding_record",
            uselist=False
        )
    )


class MatchFeedback(db.Model):
    __tablename__ = "match_feedback"
    __table_args__ = (Index("ix_match_feedback_item_a", "item_a_id"), Index("ix_match_feedback_item_b", "item_b_id"))

    id = db.Column(
        db.Integer,
        primary_key=True
    )

    item_a_id = db.Column(
        db.Integer,
        db.ForeignKey("items.id"),
        nullable=False
    )

    item_b_id = db.Column(
        db.Integer,
        db.ForeignKey("items.id"),
        nullable=False
    )

    admin_email = db.Column(
        db.String(120)
    )

    accepted = db.Column(
        db.Boolean,
        nullable=False
    )

    score = db.Column(
        db.Float
    )

    reason = db.Column(
        db.String(255)
    )

    created_at = db.Column(
        db.DateTime,
        default=datetime.utcnow
    )

    item_a = db.relationship(
        "Item",
        foreign_keys=[item_a_id]
    )

    item_b = db.relationship(
        "Item",
        foreign_keys=[item_b_id]
    )
