"""Quick test to verify retrieval is working"""
from qdrant_client import QdrantClient
from sentence_transformers import SentenceTransformer
from dotenv import load_dotenv
import os

load_dotenv()

# Setup
client = QdrantClient(url=os.getenv('QDRANT_URL'), api_key=os.getenv('QDRANT_API_KEY'))
embedder = SentenceTransformer('all-MiniLM-L6-v2')

# Test query
query = "tell me about spdy"
vec = embedder.encode(query, normalize_embeddings=True).tolist()

# Search
results = client.search(
    collection_name='spdy-chatbot',
    query_vector=vec,
    limit=5,
    with_payload=True
)

print(f"Query: {query}")
print(f"Found {len(results)} results\n")

for i, hit in enumerate(results[:5], 1):
    score = getattr(hit, 'score', 0.0)
    payload = hit.payload if hasattr(hit, 'payload') else {}
    text = payload.get('text', '')[:150]
    print(f"{i}. Score: {score:.3f}")
    print(f"   Text: {text}...")
    print()

