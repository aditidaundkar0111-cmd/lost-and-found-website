import re
import numpy as np

from difflib import SequenceMatcher

from database import db
from models import Item, ItemEmbedding
from services.embedding_service import EMBEDDING_DIMENSION, MODEL_NAME


# ============================================================
# LOAD EMBEDDING
# ============================================================

def load_embedding(item_id):
    """
    Load an item's stored embedding from MySQL.
    Returns:
        numpy array or None
    """
    record = ItemEmbedding.query.filter_by(item_id=item_id).first()
    if not record or not record.embedding or record.model_name != MODEL_NAME:
        return None

    try:
        embedding = np.frombuffer(
            record.embedding,
            dtype=np.float32
        )

        if embedding.shape != (EMBEDDING_DIMENSION,) or not np.isfinite(embedding).all():
            return None

        return embedding

    except Exception as e:
        print(f"Embedding loading error for item {item_id}: {e}")
        return None


# ============================================================
# TEXT NORMALIZATION
# ============================================================

def _normalize_text(value):
    """
    Normalize text for comparison.
    """

    if not value:
        return ""

    value = str(value).lower().strip()

    # Replace punctuation with spaces
    value = re.sub(r"[^a-z0-9\s]", " ", value)

    # Remove extra spaces
    value = re.sub(r"\s+", " ", value)

    return value


# ============================================================
# NAME SIMILARITY
# ============================================================

def _name_similarity(name1, name2):
    """
    Compare item names using SequenceMatcher.

    Example:
        "black backpack" vs "black backpack"
        -> 1.0

        "black bag" vs "black backpack"
        -> high similarity

        "bag" vs "earbuds"
        -> low similarity
    """

    a = _normalize_text(name1)
    b = _normalize_text(name2)

    if not a or not b:
        return 0.0

    # Exact match
    if a == b:
        return 1.0

    # Normal string similarity
    sequence_score = SequenceMatcher(None, a, b).ratio()

    # Token overlap
    tokens_a = set(a.split())
    tokens_b = set(b.split())

    if tokens_a and tokens_b:
        intersection = tokens_a.intersection(tokens_b)
        union = tokens_a.union(tokens_b)

        token_score = len(intersection) / len(union)
    else:
        token_score = 0.0

    # Use the stronger signal
    return max(sequence_score, token_score)


# ============================================================
# SEMANTIC SIMILARITY
# ============================================================
def cosine_similarity_score(embedding1, embedding2):
    """
    Calculate cosine similarity between two normalized embeddings.

    Returns:
        0.0 to 1.0
    """

    try:

        embedding1 = np.asarray(
            embedding1,
            dtype=np.float32
        )

        embedding2 = np.asarray(
            embedding2,
            dtype=np.float32
        )

        if embedding1.size == 0 or embedding2.size == 0:
            return 0.0

        if embedding1.shape != embedding2.shape:
            return 0.0

        denominator = float(np.linalg.norm(embedding1) * np.linalg.norm(embedding2))
        if denominator == 0:
            return 0.0
        score = float(np.dot(embedding1, embedding2) / denominator)

        # Embeddings are already normalized.
        # Keep cosine similarity directly in the 0–1 range.
        score = float(np.clip(score, 0.0, 1.0))

        return score

    except Exception as e:

        print(
            f"Cosine similarity error: {e}"
        )

        return 0.0
# ============================================================
# CATEGORY SIMILARITY
# ============================================================

def _category_similarity(category1, category2):

    a = _normalize_text(category1)
    b = _normalize_text(category2)

    if not a or not b:
        return 0.0

    return 1.0 if a == b else 0.0


# ============================================================
# COLOR SIMILARITY
# ============================================================

def _color_similarity(color1, color2):

    a = _normalize_text(color1)
    b = _normalize_text(color2)

    if not a or not b:
        return 0.0

    if a == b:
        return 1.0

    # Handles values such as:
    # "dark blue" vs "blue"
    if a in b or b in a:
        return 0.8

    return 0.0


# ============================================================
# LOCATION SIMILARITY
# ============================================================

def _location_similarity(location1, location2):

    a = _normalize_text(location1)
    b = _normalize_text(location2)

    if not a or not b:
        return 0.0

    tokens_a = set(a.split())
    tokens_b = set(b.split())

    if not tokens_a or not tokens_b:
        return 0.0

    intersection = tokens_a.intersection(tokens_b)
    union = tokens_a.union(tokens_b)

    jaccard_score = len(intersection) / len(union)

    # Also use string similarity because locations can be
    # written slightly differently.
    sequence_score = SequenceMatcher(
        None,
        a,
        b
    ).ratio()

    return max(
        jaccard_score,
        sequence_score
    )


# ============================================================
# IMAGE SIMILARITY
# ============================================================

def _image_similarity(hash1, hash2):

    if not hash1 or not hash2:
        return 0.0

    try:
        import imagehash

        h1 = imagehash.hex_to_hash(
            str(hash1)
        )

        h2 = imagehash.hex_to_hash(
            str(hash2)
        )

        distance = h1 - h2

        max_bits = h1.hash.size

        if max_bits == 0:
            return 0.0

        similarity = 1.0 - (
            distance / max_bits
        )

        return float(
            np.clip(
                similarity,
                0.0,
                1.0
            )
        )

    except Exception as e:

        print(
            f"Image similarity error: {e}"
        )

        return 0.0


# ============================================================
# MAIN MATCHING ENGINE
# ============================================================

def find_matches(
    item_id,
    threshold=0.50,
    top_k=5,
    weights=None
):
    """
    Find possible lost/found matches.

    Matching factors:

    1. Item name similarity
    2. Semantic similarity
    3. Category similarity
    4. Location similarity
    5. Color similarity
    6. Image perceptual similarity

    The system NEVER automatically confirms a match.
    It only suggests matches to the administrator.
    """

    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not 0 <= threshold <= 1:
        raise ValueError("threshold must be between 0 and 1")
    if type(top_k) is not int or not 1 <= top_k <= 100:
        raise ValueError("top_k must be an integer between 1 and 100")
    # --------------------------------------------------------
    # DEFAULT WEIGHTS
    # --------------------------------------------------------

    if weights is None:

        weights = {
            "name": 0.20,
            "semantic": 0.40,
            "category": 0.15,
            "location": 0.10,
            "color": 0.10,
            "image": 0.05
        }
    required_weights = {"name", "semantic", "category", "location", "color", "image"}
    if not isinstance(weights, dict) or set(weights) != required_weights:
        raise ValueError("weights must contain exactly the six matching factors")
    if any(isinstance(value, bool) or not isinstance(value, (int, float)) or not np.isfinite(value) or value < 0 for value in weights.values()):
        raise ValueError("weights must be finite nonnegative numbers")
    total_weight = float(sum(weights.values()))
    if total_weight <= 0:
        raise ValueError("at least one matching weight must be positive")
    weights = {key: value / total_weight for key, value in weights.items()}

    # --------------------------------------------------------
    # GET CURRENT ITEM
    # --------------------------------------------------------

    current_item = db.session.get(
        Item,
        item_id
    )

    if not current_item:

        print(
            f"Matching error: item {item_id} not found."
        )

        return []
    if current_item.status != "approved":
        return []

    # --------------------------------------------------------
    # GET CURRENT EMBEDDING
    # --------------------------------------------------------

    current_embedding = load_embedding(
        item_id
    )

    if current_embedding is None:

        print(
            f"Matching error: no embedding for item {item_id}."
        )

        return []

    # --------------------------------------------------------
    # ONLY COMPARE OPPOSITE TYPE
    # --------------------------------------------------------

    current_type = _normalize_text(
        current_item.type
    )

    if current_type == "lost":

        opposite_type = "found"

    elif current_type == "found":

        opposite_type = "lost"

    else:

        print(
            f"Invalid item type: {current_item.type}"
        )

        return []

    # --------------------------------------------------------
    # GET VERIFIED ACTIVE CANDIDATES
    # --------------------------------------------------------

    candidates = Item.query.filter_by(
        type=opposite_type,
        status="approved"
    ).all()

    print(
        f"AI Matching: item={item_id}, "
        f"type={current_type}, "
        f"candidates={len(candidates)}"
    )

    results = []
    candidate_ids = [candidate.id for candidate in candidates]
    embedding_records = ItemEmbedding.query.filter(
        ItemEmbedding.item_id.in_(candidate_ids), ItemEmbedding.model_name == MODEL_NAME
    ).all() if candidate_ids else []
    embeddings = {record.item_id: record.embedding for record in embedding_records}

    # --------------------------------------------------------
    # COMPARE EACH CANDIDATE
    # --------------------------------------------------------

    for candidate in candidates:

        raw_embedding = embeddings.get(candidate.id)
        try:
            candidate_embedding = np.frombuffer(raw_embedding, dtype=np.float32) if raw_embedding else None
            if candidate_embedding is not None and (candidate_embedding.shape != (EMBEDDING_DIMENSION,) or not np.isfinite(candidate_embedding).all()):
                candidate_embedding = None
        except (TypeError, ValueError):
            candidate_embedding = None

        if candidate_embedding is None:

            print(
                f"Skipping item {candidate.id}: "
                f"no embedding"
            )

            continue

        # ----------------------------------------------------
        # INDIVIDUAL SCORES
        # ----------------------------------------------------

        name_score = _name_similarity(
            current_item.item_name,
            candidate.item_name
        )

        semantic_score = cosine_similarity_score(
            current_embedding,
            candidate_embedding
        )

        category_score = _category_similarity(
            current_item.category,
            candidate.category
        )

        location_score = _location_similarity(
            current_item.location,
            candidate.location
        )

        color_score = _color_similarity(
            current_item.color,
            candidate.color
        )

        image_score = _image_similarity(
            current_item.image_hash,
            candidate.image_hash
        )

        # ----------------------------------------------------
        # WEIGHTED SCORE
        # ----------------------------------------------------

        combined_score = (

            weights["name"] *
            name_score

            +

            weights["semantic"] *
            semantic_score

            +

            weights["category"] *
            category_score

            +

            weights["location"] *
            location_score

            +

            weights["color"] *
            color_score

            +

            weights["image"] *
            image_score
        )

        combined_score = float(
            np.clip(
                combined_score,
                0.0,
                1.0
            )
        )

        # ----------------------------------------------------
        # CONVERT TO PERCENTAGES
        # ----------------------------------------------------

        components = {

            "name": round(
                name_score * 100,
                2
            ),

            "semantic": round(
                semantic_score * 100,
                2
            ),

            "category": round(
                category_score * 100,
                2
            ),

            "location": round(
                location_score * 100,
                2
            ),

            "color": round(
                color_score * 100,
                2
            ),

            "image": round(
                image_score * 100,
                2
            )
        }

        final_score = round(
            combined_score * 100,
            2
        )

        # ----------------------------------------------------
        # EXPLANATION
        # ----------------------------------------------------

        explanation = []

        if name_score >= 0.80:

            explanation.append(
                f"Very similar item names ({components['name']}%)."
            )

        elif name_score >= 0.50:

            explanation.append(
                f"Partially similar item names ({components['name']}%)."
            )

        if semantic_score >= 0.80:

            explanation.append(
                f"High semantic similarity ({components['semantic']}%)."
            )

        elif semantic_score >= 0.60:

            explanation.append(
                f"Moderate semantic similarity ({components['semantic']}%)."
            )

        if category_score == 1.0:

            explanation.append(
                "Same item category."
            )

        if location_score >= 0.70:

            explanation.append(
                f"Strong location similarity ({components['location']}%)."
            )

        elif location_score >= 0.40:

            explanation.append(
                f"Partial location similarity ({components['location']}%)."
            )

        if color_score >= 0.80:

            explanation.append(
                f"Matching/similar color ({components['color']}%)."
            )

        if image_score >= 0.80:

            explanation.append(
                f"High visual similarity ({components['image']}%)."
            )

        elif image_score >= 0.50:

            explanation.append(
                f"Moderate visual similarity ({components['image']}%)."
            )

        if not explanation:

            explanation.append(
                "Limited similarity across the available attributes."
            )

        # ----------------------------------------------------
        # STORE RESULT
        # ----------------------------------------------------

        results.append({

            "item": candidate,

            "combined_score": final_score,

            "components": components,

            "explanation": explanation
        })

        print(
            f"Candidate {candidate.id} "
            f"({candidate.item_name}) "
            f"=> {final_score}%"
        )

    # --------------------------------------------------------
    # FILTER
    # --------------------------------------------------------

    filtered = [

        result

        for result in results

        if result["combined_score"] >= (
            threshold * 100
        )
    ]

    # --------------------------------------------------------
    # SORT
    # --------------------------------------------------------

    filtered.sort(
        key=lambda result:
            result["combined_score"],
        reverse=True
    )

    # --------------------------------------------------------
    # TOP K
    # --------------------------------------------------------

    return filtered[:top_k]
