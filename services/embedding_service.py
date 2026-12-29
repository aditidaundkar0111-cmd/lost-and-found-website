import numpy as np

from database import db
from models import ItemEmbedding

MODEL_NAME = "all-MiniLM-L6-v2"
EMBEDDING_PROFILE = f"{MODEL_NAME}:text-v2"
EMBEDDING_DIMENSION = 384
_model = None


def get_model():
    global _model
    if _model is None:
        from sentence_transformers import SentenceTransformer
        _model = SentenceTransformer(MODEL_NAME)
    return _model


def build_item_text(item):
    return (f"Item name: {item.item_name or ''}\nCategory: {item.category or ''}\n"
            f"Type: {item.type or ''}\nColor: {item.color or ''}\n"
            f"Description: {item.description or ''}")


def generate_embedding(item):
    embedding = np.asarray(get_model().encode(build_item_text(item), normalize_embeddings=True), dtype=np.float32)
    if embedding.shape != (EMBEDDING_DIMENSION,) or not np.isfinite(embedding).all():
        raise ValueError("Sentence Transformer returned an invalid embedding.")
    return embedding


def save_embedding(item):
    """Attach the embedding to the caller's transaction; caller commits or rolls back."""
    embedding = generate_embedding(item)
    record = ItemEmbedding.query.filter_by(item_id=item.id).first()
    if record is None:
        record = ItemEmbedding(item_id=item.id, embedding=embedding.tobytes(), model_name=EMBEDDING_PROFILE)
        db.session.add(record)
    else:
        record.embedding = embedding.tobytes()
        record.model_name = EMBEDDING_PROFILE
    if item.image:
        from pathlib import Path
        import imagehash
        from PIL import Image
        from flask import current_app
        path = Path(current_app.config["UPLOAD_FOLDER"]) / item.image
        if path.is_file():
            with Image.open(path) as image:
                item.image_hash = str(imagehash.average_hash(image.convert("RGB")))
    return record
