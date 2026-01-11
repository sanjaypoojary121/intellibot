# fix_chunks_json.py
import json
from pathlib import Path

INPUT = "spdy_website_chunks.json"
OUTPUT = "spdy_website_chunks_fixed.json"

data = json.loads(Path(INPUT).read_text(encoding="utf-8"))

if isinstance(data, dict) and "chunks" in data:
    data = data["chunks"]

if isinstance(data, list):
    fixed = []
    for item in data:
        if isinstance(item, dict):
            # try to extract text content
            text = item.get("text") or item.get("chunk") or ""
            if text:
                fixed.append(text)
        elif isinstance(item, str):
            fixed.append(item)
    Path(OUTPUT).write_text(json.dumps(fixed, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"✅ Fixed file created: {OUTPUT} ({len(fixed)} chunks)")
else:
    print("❌ Invalid JSON structure.")
