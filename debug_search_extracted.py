import json
import re
from pathlib import Path

F = Path("spdy_website_pages_opt.json")

if not F.exists():
    print(f"❌ {F} not found")
    exit(1)

print(f"📖 Loading {F}...")
data = json.loads(F.read_text(encoding="utf-8"))

keywords = ["department", "departments", "hod", "established", "establishment", "year", "address", "documents for admission"]

found = {}

for i, page in enumerate(data):
    txt = " ".join([
        page.get("title","") or "",
        page.get("text","") or "",
        " ".join([pdf.get("text","") for pdf in page.get("pdf_texts",[])]),
        " ".join([ocr.get("text","") for ocr in page.get("images_ocr",[])]),
    ]).lower()
    
    for kw in keywords:
        if kw in txt:
            found.setdefault(kw, []).append({
                "page_index": i,
                "url": page.get("final_url") or page.get("url"),
                "snippet": txt[max(0, txt.find(kw)-80): txt.find(kw)+200]
            })

print(f"\n{'='*60}")
print(f"📊 SEARCH RESULTS")
print(f"{'='*60}\n")

for kw, hits in found.items():
    print(f"\n=== {kw.upper()} -> {len(hits)} hits ===")
    for h in hits[:5]:
        print(f"\nURL: {h['url']}")
        print(f"Snippet: ...{h['snippet'].replace(chr(10), ' ')[:350]}...")

if not found:
    print("\n⚠️ No matches found for any keywords!")
    print("This suggests the extraction may have missed this content.")
else:
    print(f"\n✅ Found content for {len(found)} keyword categories")

