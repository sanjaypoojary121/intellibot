# upload_to_qdrant.py
"""
Uploads structured chunks (dicts) into Qdrant Vector DB.
Supports metadata: text, source URL, title, section info.
"""

import os
import json
import time
from pathlib import Path
from tqdm import tqdm
from sentence_transformers import SentenceTransformer
from qdrant_client import QdrantClient
from qdrant_client.http import models as rest
from dotenv import load_dotenv

# ==========================================================
# 🔧 CONFIGURATION
# ==========================================================
load_dotenv()

QDRANT_URL = os.getenv("QDRANT_URL", "").strip()
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY", "").strip()
COLLECTION_NAME = os.getenv("QDRANT_COLLECTION", "spdy-chatbot")
CHUNKS_FILE = os.getenv("CHUNKS_FILE", "spdy_website_chunks.json")

DIMENSION = 384  # all-MiniLM-L6-v2
BATCH_SIZE = 64
RETRIES = 3

# ==========================================================
# 🧠 VALIDATION
# ==========================================================
if not QDRANT_URL or not QDRANT_API_KEY:
    raise SystemExit("❌ Please set QDRANT_URL and QDRANT_API_KEY in your .env file before running.")

if not Path(CHUNKS_FILE).exists():
    raise SystemExit(f"❌ Chunks file not found: {CHUNKS_FILE}")

# ==========================================================
# 🌐 QDRANT CONNECTION
# ==========================================================
print("🔄 Connecting to Qdrant...")
client = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY, timeout=60.0)

# Create collection if needed
try:
    existing = [c.name for c in client.get_collections().collections]
    if COLLECTION_NAME not in existing:
        print(f"📦 Creating collection: {COLLECTION_NAME}")
        client.create_collection(
            collection_name=COLLECTION_NAME,
            vectors_config=rest.VectorParams(size=DIMENSION, distance=rest.Distance.COSINE)
        )
    else:
        print(f"📦 Using existing collection: {COLLECTION_NAME}")
except Exception as e:
    raise SystemExit(f"⚠️ Failed to verify or create collection: {e}")

# ==========================================================
# 📚 LOAD CHUNKS
# ==========================================================
print("📖 Loading chunks...")
try:
    chunks = json.loads(Path(CHUNKS_FILE).read_text(encoding="utf-8"))
except json.JSONDecodeError:
    raise SystemExit(f"❌ Invalid JSON in {CHUNKS_FILE}")

if not isinstance(chunks, list):
    raise SystemExit("❌ Chunks file must be a list.")

print(f"✅ Loaded {len(chunks)} chunks")

# ==========================================================
# 🧠 EMBEDDING MODEL
# ==========================================================
print("🧠 Loading embedding model (all-MiniLM-L6-v2)...")
embedder = SentenceTransformer("all-MiniLM-L6-v2", device="cpu")

# ==========================================================
# 🔢 ENCODE AND PREPARE DATA
# ==========================================================
points = []
print("⚙️ Encoding chunks...")

for idx, item in enumerate(tqdm(chunks, desc="Encoding", unit="chunk")):

    # Validate dictionary format
    if not isinstance(item, dict) or "text" not in item:
        print(f"⚠️ Skipped invalid chunk at index {idx}")
        continue

    text = item["text"]

    try:
        vector = embedder.encode(text, normalize_embeddings=True).tolist()
    except Exception as e:
        print(f"⚠️ Encoding failed for chunk {idx}: {e}")
        continue

    # Qdrant payload includes all metadata
    payload = {
        "text": text,
        "source": item.get("source", ""),
        "title": item.get("title", ""),
        "section_heading": item.get("section_heading", ""),
    }

    points.append(
        rest.PointStruct(id=idx, vector=vector, payload=payload)
    )

print(f"✅ Prepared {len(points)} vectors for upload.")

# ==========================================================
# 🚀 UPLOAD TO QDRANT (BATCHED)
# ==========================================================
print(f"⬆️ Uploading to Qdrant in batches of {BATCH_SIZE}...")

for start in range(0, len(points), BATCH_SIZE):
    batch = points[start:start + BATCH_SIZE]
    for attempt in range(1, RETRIES + 1):
        try:
            client.upsert(collection_name=COLLECTION_NAME, points=batch)
            break
        except Exception as e:
            print(f"⚠️ Upload attempt {attempt}/{RETRIES} failed: {e}")
            if attempt == RETRIES:
                raise
            wait = 2 ** attempt
            print(f"⏳ Retrying in {wait}s...")
            time.sleep(wait)

# ==========================================================
# ✅ DONE
# ==========================================================
print(f"🎉 Successfully uploaded {len(points)} vectors to Qdrant collection '{COLLECTION_NAME}'!")
print("🚀 Qdrant is now ready for semantic retrieval.")
