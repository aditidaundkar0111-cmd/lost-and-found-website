from sentence_transformers import SentenceTransformer
import numpy as np
from models import ItemEmbedding
from database import db
from PIL import Image
import imagehash
from pathlib import Path


model = SentenceTransformer("all-MiniLM-L6-v2")


def build_item_text(item):

    return f"""
    Item name: {item.item_name or ''}
    Category: {item.category or ''}
    Type: {item.type or ''}
    Color: {item.color or ''}
    Description: {item.description or ''}
    Location: {item.location or ''}
    """

def generate_embedding(item):
    text = build_item_text(item)

    embedding = model.encode(
        text,
        normalize_embeddings=True
    )

    return embedding.astype(np.float32)


def save_embedding(item):

    embedding = generate_embedding(item)

    embedding_record = ItemEmbedding(
        item_id=item.id,
        embedding=embedding.tobytes(),
        model_name="all-MiniLM-L6-v2"
    )

    db.session.add(embedding_record)

    # Generate image perceptual hash
    if item.image:

        try:
            project_root = Path(__file__).resolve().parent.parent
            img_path = project_root / "static" / "uploads" / item.image

            if img_path.exists():

                img = Image.open(img_path)

                # Convert to RGB for consistent hashing
                img = img.convert("RGB")

                ah = imagehash.average_hash(img)

                item.image_hash = str(ah)

        except Exception as e:

            print(
                f"⚠️ Image hash generation failed "
                f"for item {item.id}: {e}"
            )

    db.session.commit()

    return embedding_record