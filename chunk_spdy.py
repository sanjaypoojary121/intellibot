# chunk_spdy_optimized.py
import json
from pathlib import Path

# Input/output files
INPUT_FILE = "spdy_website_pages_opt.json"   # from web extractor
OUTPUT_FILE = "spdy_website_chunks.json"      # chunked output

# Chunking parameters
MAX_WORDS = 120
OVERLAP = 30


# ------------------------- Utility Functions -------------------------

def normalize_text(s: str) -> str:
    """Normalize whitespace and strip unwanted characters."""
    return " ".join(s.split()).strip()


def split_into_chunks(text: str, max_words=MAX_WORDS, overlap=OVERLAP):
    """Split long text into chunks with overlap and sentence-awareness."""
    words = text.split()
    if len(words) <= max_words:
        return [normalize_text(text)]

    chunks = []
    start = 0
    while start < len(words):
        end = min(start + max_words, len(words))
        chunk = " ".join(words[start:end])

        # ensure chunk ends nicely at sentence boundary
        if not chunk.endswith(('.', '?', '!', ';')):
            chunk += '.'

        chunks.append(normalize_text(chunk))
        start += max_words - overlap
    return chunks


def make_heading_chunk(tag: str, text: str) -> str:
    """Add heading tag for better context in retrieval."""
    t = normalize_text(text)
    if not t:
        return ""
    return f"[{tag.upper()}] {t}"


# ------------------------- Chunk Builder -------------------------

def process_page(page: dict, max_words=MAX_WORDS, overlap=OVERLAP):
    """
    Process a single page into context-aware chunks.
    Includes titles, headings, sections, and fallback text.
    Deduplicates content and attaches metadata.
    """
    chunks = []
    seen = set()

    page_url = page.get("final_url") or page.get("url") or ""
    page_title = normalize_text(page.get("title", ""))

    def add_chunk(text, section_heading=None):
        """Add chunk if new and valid."""
        n = normalize_text(text)
        if not n or n.lower() in seen:
            return
        seen.add(n.lower())

        # Add metadata (useful for Qdrant or other vector DBs)
        chunks.append({
            "text": n,
            "source": page_url,
            "title": page_title,
            "section_heading": section_heading or ""
        })

    # 1️⃣ Title
    if page_title:
        add_chunk(make_heading_chunk("TITLE", page_title))

    # 2️⃣ Top-level headings
    for h in page.get("headings", []):
        if isinstance(h, dict):
            tag = h.get("tag", "h")
            text = h.get("text", "")
            add_chunk(make_heading_chunk(tag, text))
        else:
            add_chunk(make_heading_chunk("H", str(h)))

    # 3️⃣ Structured sections (main content)
    for sec in page.get("sections", []):
        if not isinstance(sec, dict):
            continue

        sec_heading = normalize_text(sec.get("heading", ""))
        sec_text = normalize_text(sec.get("text", ""))
        sec_tag = sec.get("tag", "SEC").upper()

        # Combine heading + section text
        if sec_heading and sec_heading.lower() != "general":
            combined = f"{page_title} — [{sec_tag}] {sec_heading}: {sec_text}"
        else:
            combined = f"{page_title} — [{sec_tag}] {sec_text}"

        # Split into sub-chunks
        for c in split_into_chunks(combined, max_words, overlap):
            add_chunk(c, section_heading=sec_heading)

    # 4️⃣ Fallback (page-level text)
    page_text = normalize_text(
        page.get("text") or page.get("content") or page.get("body") or ""
    )
    if page_text:
        for c in split_into_chunks(page_text, max_words, overlap):
            add_chunk(c)

    return chunks


# ------------------------- Main Routine -------------------------

def main():
    print("📑 Loading extracted data...")
    input_path = Path(INPUT_FILE)
    if not input_path.exists():
        print(f"❌ Input file not found: {INPUT_FILE}")
        return

    data = json.loads(input_path.read_text(encoding="utf-8"))
    all_chunks = []

    print(f"🔍 Processing {len(data)} pages...")
    for i, page in enumerate(data, 1):
        url = page.get("url") or page.get("final_url") or "unknown"
        print(f"  → Page {i}/{len(data)}: {url}")
        page_chunks = process_page(page)
        all_chunks.extend(page_chunks)

    # Save final output
    Path(OUTPUT_FILE).write_text(
        json.dumps(all_chunks, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )

    print(f"\n✅ Chunking complete: {len(all_chunks)} chunks saved to {OUTPUT_FILE}")


if __name__ == "__main__":
    main()
