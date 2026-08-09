from database import db
from models import Item
from services.embedding_service import save_embedding

def create_item(
    user_id,
    item_name,
    category,
    type,
    color,
    description,
    location,
    image,
    status="pending"
):
    item = Item(
        user_id=user_id,
        item_name=item_name,
        category=category,
        type=type,
        color=color,
        description=description,
        location=location,
        image=image,
        status=status
    )

    # Save item first
    db.session.add(item)
    db.session.commit()

    # Now item.id exists
    save_embedding(item)

    return item


def get_all_items():
    return Item.query.all()


def get_item(item_id):
    return db.session.get(Item, item_id)


def delete_item(item_id):
    item = db.session.get(Item, item_id)

    if item:
        db.session.delete(item)
        db.session.commit()


def update_status(item_id, status):
    item = db.session.get(Item, item_id)

    if item:
        item.status = status
        db.session.commit()