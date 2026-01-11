# app.py (patched with improved retrieval, re-ranking, and hybrid filtering)
import os
import re
import time
import random
import logging
import numpy as np
from flask import Flask, request, jsonify, render_template
from qdrant_client import QdrantClient
from sentence_transformers import SentenceTransformer
from dotenv import load_dotenv, find_dotenv
import google.generativeai as genai
import nltk
from nltk.corpus import wordnet

# ----------------- CONFIG -----------------
_dotenv_path = find_dotenv(usecwd=True)
load_dotenv(_dotenv_path or None)
print(f"✅ Loaded .env from: {_dotenv_path or 'default environment'}")

# ENV Variables
QDRANT_URL = os.getenv("QDRANT_URL", "").strip()
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY", "").strip()
COLLECTION_NAME = os.getenv("QDRANT_COLLECTION", "spdy-chatbot")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-1.5-flash").strip()

# Confidence threshold (tunable)
# Note: For cosine similarity with normalized embeddings, scores range from -1 to 1
# But typically we see 0.3-0.8 for relevant results
CONFIDENCE_THRESHOLD = float(os.getenv("CONFIDENCE_THRESHOLD", "0.25"))

# Validate (fail fast)
if not QDRANT_URL or not QDRANT_API_KEY:
    raise ValueError("❌ QDRANT_URL and QDRANT_API_KEY must be set in .env")
if not GEMINI_API_KEY:
    raise ValueError("❌ GEMINI_API_KEY must be set in .env")

# ----------------- INITIALIZATION -----------------
app = Flask(__name__)
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger("spdy-chatbot")

# Qdrant client - initialize without testing connection immediately
qdrant_client = None
try:
    qdrant_client = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY, timeout=30.0, check_compatibility=False)
    logger.info("✅ Qdrant client initialized")
except Exception as e:
    logger.error(f"❌ Failed to initialize Qdrant client: {e}")
    logger.warning("⚠️ App will start but Qdrant features will be unavailable. Check your QDRANT_URL and QDRANT_API_KEY in .env")

# Embedding model (load once)
embedder = SentenceTransformer("all-MiniLM-L6-v2", device="cpu")
logger.info("✅ Embedding model loaded")

# Gemini setup
genai.configure(api_key=GEMINI_API_KEY)
try:
    model = genai.GenerativeModel(GEMINI_MODEL)
    logger.info(f"✅ Gemini model initialized: {GEMINI_MODEL}")
except Exception as e:
    logger.warning(f"⚠️ Could not instantiate GenerativeModel (ok if using different SDK): {e}")
    model = None

# NLTK (download quietly)
nltk.download("wordnet", quiet=True)
nltk.download("omw-1.4", quiet=True)

# ----------------- HELPERS -----------------

def is_department_query(query: str) -> bool:
    """Detect if query is asking about departments."""
    q = query.lower()
    tokens = ["department", "departments", "list the departments", "which departments", 
              "what departments", "list departments", "all departments"]
    return any(token in q for token in tokens)

def preprocess_with_synonyms(query: str) -> str:
    """Improved query expansion with WordNet synonyms."""
    words = query.split()
    expanded = []
    for word in words:
        try:
            syns = wordnet.synsets(word)
            if syns:
                # Get multiple synonyms, not just first
                for syn in syns[:2]:  # Take up to 2 synsets
                    lemmas = syn.lemmas()
                    if lemmas:
                        expanded_word = lemmas[0].name().replace("_", " ")
                        if expanded_word.lower() != word.lower():
                            expanded.append(expanded_word)
        except Exception:
            pass
        expanded.append(word)
    return " ".join(dict.fromkeys(expanded))  # dedupe

def retrieve_with_qdrant(query, k=12, use_hybrid=False):
    """
    Retrieve relevant chunks from Qdrant using Qdrant's built-in cosine similarity.
    Returns (results_texts, scores, sources_list)
    Each `sources_list` entry is a dict: {'url':..., 'title':..., 'section_heading':...}
    """
    if qdrant_client is None:
        logger.error("Qdrant client is not initialized. Cannot retrieve data.")
        return ["No Data Available - Qdrant connection failed"], [0.0], []
    
    try:
        vec = embedder.encode(query, normalize_embeddings=True).tolist()
        
        # For department queries, retrieve more candidates for filtering
        search_k = 50 if use_hybrid else k
        
        res = qdrant_client.search(
            collection_name=COLLECTION_NAME,
            query_vector=vec,
            limit=search_k,
            with_payload=True
        )
        
        scored = []
        for h in res:
            try:
                # Get Qdrant's score (already cosine similarity for normalized embeddings)
                score = getattr(h, "score", None)
                if score is None:
                    # Fallback: try to get score from dict
                    score = h.get("score", 0.0) if isinstance(h, dict) else 0.0
                
                # Get payload
                if hasattr(h, "payload"):
                    payload = h.payload
                elif isinstance(h, dict):
                    payload = h.get("payload", {})
                else:
                    payload = {}
                
                text = (payload.get("text") or "").strip()
                
                if text:
                    scored.append((score, text, payload))
            except Exception as e:
                logger.warning(f"Error processing hit: {e}")
                continue
        
        # Sort by score (Qdrant returns highest scores first, but let's ensure)
        scored.sort(key=lambda x: x[0], reverse=True)
        
        # Hybrid filtering for department queries
        if use_hybrid and is_department_query(query):
            # Boost chunks with department-related metadata
            filtered_scored = []
            for score, text, payload in scored:
                url = (payload.get("source") or "").lower()
                title = (payload.get("title") or "").lower()
                heading = (payload.get("section_heading") or "").lower()
                
                # Boost score if metadata matches
                if any(term in url or term in title or term in heading 
                       for term in ["department", "academics", "departments"]):
                    score += 0.05  # Small boost
                
                filtered_scored.append((score, text, payload))
            
            # Re-sort after boosting
            filtered_scored.sort(key=lambda x: x[0], reverse=True)
            scored = filtered_scored
        
        # Take top k
        top_k = scored[:k]
        
        texts = [t for s, t, p in top_k]
        scores = [s for s, t, p in top_k]
        sources = [{
            "url": p.get("source", ""),
            "title": p.get("title", ""),
            "section_heading": p.get("section_heading", "")
        } for s, t, p in top_k]
        
        # Log top results for debugging
        if scores:
            logger.info(f"Retrieved {len(texts)} chunks. Top score: {scores[0]:.3f}")
            if len(scored) > 1:
                logger.debug(f"Top 3 scores: {[f'{s:.3f}' for s, _, _ in scored[:3]]}")
        else:
            logger.warning(f"No results retrieved for query: {query[:50]}")
        
        return texts, scores, sources
        
    except Exception as e:
        logger.exception("Qdrant retrieval failed")
        return ["No Data Available"], [0.0], []

def filter_by_confidence(results, confidences, threshold=CONFIDENCE_THRESHOLD):
    """Filter results based on confidence threshold using top score."""
    if not results or not confidences:
        logger.warning("No results or confidences provided")
        return ["No Data Available"]
    
    # Filter out None values and get maximum confidence score
    valid_confidences = [c for c in confidences if c is not None]
    if not valid_confidences:
        logger.warning("No valid confidence scores")
        return ["No Data Available"]
    
    top_score = max(valid_confidences)
    
    logger.info(f"Top confidence score: {top_score:.3f} (threshold: {threshold:.3f})")
    
    if top_score < threshold:
        logger.warning(f"Confidence {top_score:.3f} below threshold {threshold:.3f} - filtering out")
        return ["No Data Available"]
    
    logger.info(f"Confidence check passed: {top_score:.3f} >= {threshold:.3f}")
    return results

def amir_pipeline(query: str):
    """
    AMIR pipeline with improved query expansion and hybrid retrieval.
    """
    q = query.strip()
    
    # Conversation shortcuts
    if q.lower() in {"hi", "hello", "hey", "good morning", "good evening", "how are you"}:
        return ["__CONVERSATION__"], []
    
    # Step 1: Direct retrieval with hybrid filtering if applicable
    use_hybrid = is_department_query(query)
    results, scores, sources = retrieve_with_qdrant(query, k=12, use_hybrid=use_hybrid)
    filtered = filter_by_confidence(results, scores, threshold=CONFIDENCE_THRESHOLD)
    
    # Step 2: Synonym expansion if needed
    if filtered == ["No Data Available"]:
        logger.info("Initial retrieval failed, trying synonym expansion...")
        expanded = preprocess_with_synonyms(query)
        logger.debug(f"Expanded query: {expanded}")
        results, scores, sources = retrieve_with_qdrant(expanded, k=12, use_hybrid=use_hybrid)
        filtered = filter_by_confidence(results, scores, threshold=CONFIDENCE_THRESHOLD - 0.02)
    
    # Step 3: If still no results, try with even lower threshold
    if filtered == ["No Data Available"]:
        logger.info("Synonym expansion failed, trying with lower threshold...")
        results, scores, sources = retrieve_with_qdrant(query, k=20, use_hybrid=use_hybrid)
        filtered = filter_by_confidence(results, scores, threshold=CONFIDENCE_THRESHOLD - 0.05)
    
    return filtered, sources

# ----------------- GEMINI CALL -----------------
def generate_response_with_gemini(query: str, context_chunks, sources_list=None):
    """Generate response using Gemini with improved prompt."""
    # Conversation shortcuts
    if context_chunks == ["__CONVERSATION__"]:
        q = query.lower()
        if any(g in q for g in ["hi", "hello", "hey"]):
            return "👋 Hi! How can I assist you today?"
        if "how are you" in q:
            return "😊 I'm doing great, thanks! How can I help?"

    if not context_chunks or context_chunks == ["No Data Available"]:
        return "❌ No Data Available"

    # Limit chunks and context size
    limited_chunks = context_chunks[:3]
    context = "\n".join([f"[Chunk {i+1}]: {chunk}" for i, chunk in enumerate(limited_chunks)])
    if len(context) > 4000:
        context = context[:4000]

    # Build source list for prompt
    source_text = ""
    if sources_list:
        unique_sources = []
        seen_urls = set()
        for s in sources_list[:2]:  # Top 2 sourcess
            url = s.get("url", "")
            if url and url not in seen_urls:
                unique_sources.append(url)
                seen_urls.add(url)
        if unique_sources:
            source_text = "\n\nSources:\n" + "\n".join([f"- {url}" for url in unique_sources])

    # Improved prompt with stricter instructions
    prompt = f"""You are a helpful assistant for SPDY Institute (Academy of Technology). Answer questions using ONLY the context provided below.

CRITICAL RULES:
1. Use ONLY information from the context. Do not use any external knowledge.
2. If the answer cannot be found in the context, reply EXACTLY: "❌ No Data Available"
3. Be concise and accurate. For lists (like departments), format as a bullet list.
4. Always include the source URL at the end if available.

Context:
{context}

Question: {query}

Answer (use only the context above, or reply "❌ No Data Available" if not found):"""

    # Try different genai call styles depending on SDK
    for attempt in range(3):
        try:
            text = ""
            if model is not None:
                try:
                    response = model.generate_content(prompt)
                    # Handle different response structures
                    if hasattr(response, "text"):
                        text = response.text
                    elif hasattr(response, "candidates") and response.candidates:
                        if hasattr(response.candidates[0], "content"):
                            text = response.candidates[0].content.parts[0].text if response.candidates[0].content.parts else ""
                        elif hasattr(response.candidates[0], "text"):
                            text = response.candidates[0].text
                    elif isinstance(response, str):
                        text = response
                    else:
                        # Try to extract text from response object
                        text = str(response)
                except Exception as e1:
                    logger.debug(f"generate_content failed: {e1}")
                    try:
                        # Fallback to generate method
                        response = model.generate(prompt)
                        if hasattr(response, "text"):
                            text = response.text
                        elif isinstance(response, (list, tuple)) and response:
                            text = response[0].text if hasattr(response[0], "text") else str(response[0])
                        else:
                            text = str(response)
                    except Exception as e2:
                        logger.debug(f"generate failed: {e2}")
                        text = ""
            else:
                try:
                    response = genai.generate(model=GEMINI_MODEL, prompt=prompt)
                    if hasattr(response, "text"):
                        text = response.text
                    else:
                        text = str(response)
                except Exception as e3:
                    logger.debug(f"genai.generate failed: {e3}")
                    text = ""
            
            clean_text = (text or "").strip()
            if not clean_text:
                logger.warning(f"Empty response from Gemini (attempt {attempt + 1})")
                if attempt < 2:
                    continue
                raise RuntimeError("Empty response from Gemini after 3 attempts")

            # Safety trims
            if len(clean_text) > 1200:
                clean_text = clean_text[:1200].rsplit(".", 1)[0] + "."

            # Normalize whitespace
            clean_text = re.sub(r"\s{2,}", " ", clean_text).strip()
            
            # Ensure "No Data Available" format is consistent
            if "no data" in clean_text.lower() and "❌" not in clean_text:
                clean_text = "❌ No Data Available"
            
            # Append source if not already included
            if source_text and "source" not in clean_text.lower() and "❌" not in clean_text:
                clean_text += source_text
            
            return clean_text or "❌ No Data Available"
            
        except Exception as e:
            msg = str(e).lower()
            logger.error("Gemini call failed (attempt %s): %s", attempt + 1, e, exc_info=True)
            if "429" in msg or "quota" in msg or "rate limit" in msg:
                wait_time = 1.5 + random.random()
                logger.info(f"Rate limited, waiting {wait_time:.2f}s...")
                time.sleep(wait_time)
                continue
            if attempt < 2:
                time.sleep(0.5)
                continue
            break

    return "❌ No Data Available"

# ----------------- ROUTES -----------------
@app.route("/")
def index():
    return render_template("index.html")

@app.route("/health", methods=["GET"])
def health():
    """Health check endpoint."""
    try:
        qdrant_status = {
            "connected": False,
            "collection_exists": False,
            "error": None
        }
        
        if qdrant_client is not None:
            try:
                collections = qdrant_client.get_collections()
                collection_names = [c.name for c in collections.collections] if hasattr(collections, 'collections') else []
                has_collection = COLLECTION_NAME in collection_names
                qdrant_status["connected"] = True
                qdrant_status["collection_exists"] = has_collection
                qdrant_status["collection_name"] = COLLECTION_NAME
            except Exception as e:
                qdrant_status["error"] = str(e)
                logger.error(f"Qdrant health check failed: {e}")
        else:
            qdrant_status["error"] = "Qdrant client not initialized"
        
        return jsonify({
            "status": "ok" if qdrant_status["connected"] else "partial",
            "qdrant": qdrant_status,
            "gemini_configured": model is not None,
            "embedder_loaded": embedder is not None
        })
    except Exception as e:
        logger.exception("Health endpoint error")
        return jsonify({
            "status": "error",
            "error": str(e)
        }), 500

@app.route("/chat", methods=["POST"])
def chat():
    try:
        data = request.get_json(force=True)
        query = data.get("query", "").strip()
        if not query:
            return jsonify({"answer": "⚠️ Please enter a query.", "sources": []})

        logger.info(f"Query received: {query}")
        
        try:
            context_chunks, sources = amir_pipeline(query)
            logger.info(f"Retrieved {len(context_chunks)} chunks, {len(sources)} sources")
        except Exception as e:
            logger.error(f"AMIR pipeline failed: {e}", exc_info=True)
            return jsonify({"answer": "❌ Error retrieving information. Please try again.", "sources": []})
        
        try:
            answer = generate_response_with_gemini(query, context_chunks, sources)
            logger.info(f"Generated answer (length: {len(answer)})")
        except Exception as e:
            logger.error(f"Gemini generation failed: {e}", exc_info=True)
            return jsonify({"answer": "❌ Error generating response. Please try again.", "sources": []})

        # Dedupe sources by URL
        unique_sources, seen = [], set()
        for s in sources:
            url = s.get("url") or ""
            if url and url not in seen:
                unique_sources.append(s)
                seen.add(url)

        logger.info(f"Answer generated. Sources: {len(unique_sources)}")
        
        return jsonify({"answer": answer, "sources": unique_sources})
    except Exception as e:
        logger.error(f"Chat endpoint error: {e}", exc_info=True)
        return jsonify({"answer": "❌ An unexpected error occurred. Please try again.", "sources": []}), 500

# ----------------- MAIN -----------------
if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
