from datetime import date

from database import db
from models import Item, ItemEmbedding, MatchFeedback
from services.embedding_service import save_embedding

ITEM_TYPES = {"lost", "found"}
ITEM_STATUSES = {"pending", "approved", "rejected", "resolved", "matched"}
STATUS_TRANSITIONS = {
    "pending": {"approved", "rejected"},
    "rejected": {"pending"},
    "approved": {"matched", "resolved"},
    "matched": {"resolved"},
    "resolved": set(),
}

def create_item(
    user_id,
    item_name,
    category,
    type,
    color,
    description,
    location,
    image,
    status="pending",
    item_date=None
):
    if type not in {"lost", "found"}:
        raise ValueError("Item type must be lost or found.")
    if status not in ITEM_STATUSES:
        raise ValueError("Invalid item status.")
    if not item_name or len(item_name) > 100 or not category or len(category) > 50:
        raise ValueError("Item name and category must fit their allowed lengths.")
    if (color and len(color) > 50) or (location and len(location) > 100) or (description and len(description) > 10000):
        raise ValueError("One or more item fields exceed the allowed length.")
    item = Item(
        user_id=user_id,
        item_name=item_name,
        category=category,
        type=type,
        color=color,
        description=description,
        location=location,
        image=image,
        status=status,
        item_date=item_date or date.today()
    )

    db.session.add(item)
    try:
        db.session.flush()
        save_embedding(item)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    return item


def get_all_items():
    return Item.query.all()


def get_item(item_id):
    return db.session.get(Item, item_id)


def delete_item(item_id):
    item = db.session.get(Item, item_id)

    if item:
        ItemEmbedding.query.filter_by(item_id=item.id).delete(synchronize_session=False)
        MatchFeedback.query.filter(
            db.or_(MatchFeedback.item_a_id == item.id, MatchFeedback.item_b_id == item.id)
        ).delete(synchronize_session=False)
        db.session.delete(item)
        db.session.commit()


def update_status(item_id, status):
    if status not in ITEM_STATUSES:
        raise ValueError("Invalid item status.")
    item = db.session.get(Item, item_id)

    if not item:
        return None
    if status not in STATUS_TRANSITIONS.get(item.status, set()):
        raise ValueError(f"Invalid status transition: {item.status} to {status}.")
    item.status = status
    db.session.commit()
    return item


def update_item(item_id, *, item_name, category, item_type, color, description, location, item_date, image=None):
    if item_type not in ITEM_TYPES:
        raise ValueError("Item type must be lost or found.")
    if not item_name or len(item_name) > 100 or not category or len(category) > 50:
        raise ValueError("Item name and category must fit their allowed lengths.")
    if (color and len(color) > 50) or (location and len(location) > 100) or (description and len(description) > 10000):
        raise ValueError("One or more item fields exceed the allowed length.")
    item = db.session.get(Item, item_id)
    if not item:
        return None
    if item.status not in {"pending", "rejected"}:
        raise ValueError("Only pending or rejected reports can be edited.")
    try:
        item.item_name = item_name
        item.category = category
        item.type = item_type
        item.color = color
        item.description = description
        item.location = location
        item.item_date = item_date
        if image:
            item.image = image
        if item.status == "rejected":
            item.status = "pending"
        db.session.flush()
        save_embedding(item)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return item
