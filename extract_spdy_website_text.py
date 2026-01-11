import os
import re
import json
import time
import asyncio
import hashlib
import logging
import tempfile
from urllib.parse import urljoin, urlparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

import aiohttp
from aiohttp import ClientTimeout
from bs4 import BeautifulSoup

# Playwright async
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError, Error as PlaywrightError

# CPU-bound libs (sync) we'll run in executor
import fitz      # PyMuPDF
import pdfplumber
from PIL import Image, ImageOps
import pytesseract
import shutil

# ---------------- CONFIG ----------------
START_URL = "https://spyd.vercel.app/"   # change to https://spdy.ac.in/ when ready
MAX_DEPTH = 3
MAX_PAGES = 800
OUTPUT_JSON = "spdy_website_pages_opt.json"
OUTPUT_TEXT = "spdy_website_full_content_opt.txt"
CHECKPOINT_FILE = "crawl_checkpoint.json"
CONCURRENCY = 6                    # pages processed concurrently
NAV_TIMEOUT_MS = 45000
SCROLL_PAUSE = 0.35
WAIT_AFTER_RENDER = 0.7
USER_AGENT = "Mozilla/5.0 (compatible; SPDYBot/1.1; +https://example.com/bot)"
REQUEST_TIMEOUT = 25
POLITE_DELAY_PER_DOMAIN = 0.5      # seconds between requests to same domain
MAX_IMAGE_DIMENSION = 1600         # resize images larger than this for faster OCR
MIN_IMAGE_OCR_PIXELS = 15000       # skip images smaller than this area

# ThreadPool for CPU tasks (PDF parse, OCR)
CPU_POOL = ThreadPoolExecutor(max_workers=4)

# Logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("crawler")

# Detect tesseract binary (external program) and configure pytesseract.
try:
    TESSERACT_CMD = shutil.which("tesseract")
    if not TESSERACT_CMD:
        # check common Windows locations
        possible = [r"C:\\Program Files\\Tesseract-OCR\\tesseract.exe",
                    r"C:\\Program Files (x86)\\Tesseract-OCR\\tesseract.exe"]
        for p in possible:
            if os.path.exists(p):
                TESSERACT_CMD = p
                break
    if TESSERACT_CMD:
        pytesseract.pytesseract.tesseract_cmd = TESSERACT_CMD
        HAS_TESSERACT = True
        logger.info(f"Tesseract found at: {TESSERACT_CMD}")
    else:
        HAS_TESSERACT = False
        logger.warning("Tesseract binary not found. Image OCR will be disabled until Tesseract is installed and in PATH.")
except Exception:
    HAS_TESSERACT = False

# ---------------- UTIL ----------------
def clean(text: str) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", text).strip()


def compute_hash(*parts) -> str:
    h = hashlib.sha256()
    for p in parts:
        if p is None:
            p = ""
        if isinstance(p, (dict, list)):
            p = json.dumps(p, ensure_ascii=False, sort_keys=True)
        h.update(str(p).encode("utf-8"))
    return h.hexdigest()


# Small robust async GET for bytes using aiohttp
async def safe_get_bytes(session: aiohttp.ClientSession, url: str, timeout=REQUEST_TIMEOUT):
    try:
        async with session.get(url, timeout=ClientTimeout(total=timeout), allow_redirects=True) as resp:
            if resp.status == 200:
                return await resp.read()
            else:
                logger.debug(f"non-200 {resp.status} for {url}")
    except Exception as e:
        logger.debug(f"safe_get_bytes error {url}: {e}")
    return None


# Run sync PDF extraction in executor
def _extract_text_from_pdf_bytes_sync(pdf_bytes: bytes) -> str:
    if not pdf_bytes:
        return ""
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp:
            tmp.write(pdf_bytes)
            tmp_path = tmp.name
        try:
            texts = []
            # Prefer PyMuPDF for speed
            doc = fitz.open(tmp_path)
            for page in doc:
                texts.append(page.get_text("text") or "")
            doc.close()
            return clean("\n".join(texts))
        finally:
            try: os.unlink(tmp_path)
            except: pass
    except Exception:
        # fallback to pdfplumber
        try:
            with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp:
                tmp.write(pdf_bytes)
                tmp_path = tmp.name
            try:
                texts = []
                with pdfplumber.open(tmp_path) as pdf:
                    for p in pdf.pages:
                        texts.append(p.extract_text() or "")
                return clean("\n".join(texts))
            finally:
                try: os.unlink(tmp_path)
                except: pass
        except Exception as e:
            logger.exception("pdf extraction failed")
            return f"[PDF-ERROR] {e}"


async def extract_text_from_pdf_bytes(pdf_bytes: bytes):
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(CPU_POOL, _extract_text_from_pdf_bytes_sync, pdf_bytes)


# Image OCR in executor (resizing + skip small images)
def _extract_text_from_image_bytes_sync(img_bytes: bytes) -> str:
    if not img_bytes:
        return ""
    try:
        if not globals().get("HAS_TESSERACT", False):
            logger.debug("Tesseract not available; skipping image OCR")
            return ""
        from io import BytesIO
        im = Image.open(BytesIO(img_bytes)).convert("RGB")
        w, h = im.size
        if w * h < MIN_IMAGE_OCR_PIXELS:
            return ""  # skip tiny images (likely icons / logos)
        # Resize if too large
        max_dim = max(w, h)
        if max_dim > MAX_IMAGE_DIMENSION:
            scale = MAX_IMAGE_DIMENSION / max_dim
            new_size = (int(w * scale), int(h * scale))
            im = im.resize(new_size, Image.LANCZOS)
        text = pytesseract.image_to_string(im)
        return clean(text)
    except Exception:
        logger.exception("image OCR failed")
        return ""


async def extract_text_from_image_bytes(img_bytes: bytes):
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(CPU_POOL, _extract_text_from_image_bytes_sync, img_bytes)


# Basic HTML structured parsing (fallback)
def parse_html_structured(html: str, base_url: str):
    soup = BeautifulSoup(html, "lxml")
    headings = []
    for level in range(1, 7):
        for h in soup.find_all(f"h{level}"):
            tx = clean(h.get_text(" ", strip=True))
            if tx:
                headings.append({"tag": f"h{level}", "text": tx})

    paragraphs = [clean(p.get_text(" ", strip=True)) for p in soup.find_all("p") if clean(p.get_text())]
    lists = [[clean(li.get_text(" ", strip=True)) for li in ul.find_all("li")] for ul in soup.find_all(["ul", "ol"])]
    # tables
    def table_to_text(bs_table):
        rows = []
        for tr in bs_table.find_all("tr"):
            cells = [clean(td.get_text(" ", strip=True)) for td in tr.find_all(["td", "th"])]
            if any(cells):
                rows.append(" | ".join(cells))
        return "\n".join(rows)
    tables = [table_to_text(t) for t in soup.find_all("table")]

    jsonld = []
    for s in soup.find_all("script", type="application/ld+json"):
        try: jsonld.append(json.loads(s.string or "{}"))
        except: jsonld.append({"raw": (s.get_text() or "")[:500]})

    anchors = [a.get("href") for a in soup.find_all("a", href=True)]
    images = [{"src": urljoin(base_url, img.get("src")), "alt": img.get("alt", "")}
              for img in soup.find_all("img") if img.get("src")]

    # create sections: pin-to-pin (heading followed by closest content)
    sections = []
    elems = soup.find_all(["h1","h2","h3","h4","h5","h6","p","ul","ol","table"])
    current_heading = None
    for el in elems:
        tag = el.name.lower()
        text = clean(el.get_text(" ", strip=True))
        if not text:
            continue
        if tag.startswith("h"):
            current_heading = text
        else:
            sections.append({"heading": current_heading or "General", "text": text, "tag": tag})

    return {
        "headings": headings,
        "paragraphs": paragraphs,
        "lists": lists,
        "tables": tables,
        "jsonld": jsonld,
        "anchors": anchors,
        "images": images,
        "sections": sections,
    }


# ---------------- New helpers: browser-based structure extraction & chunking ----------------
async def extract_page_structure(page, base_url: str):
    """
    Run in-browser JS to collect ordered nodes, headings, anchors, images and jsonld.
    Returns structured dict or None on failure.
    """
    # Try clicking common sliders/controls lightly
    try:
        await page.evaluate("""() => {
            const selectors = ['.carousel-control-next', '.carousel-control-prev', '.slick-next', '.slick-prev', '.swiper-button-next', '.swiper-button-prev'];
            for (const s of selectors) {
                const el = document.querySelector(s);
                if (el && typeof el.click === 'function') {
                    try { el.click(); } catch(e) {}
                }
            }
        }""")
        await asyncio.sleep(0.2)
    except Exception:
        pass

    js = """
    (base_url) => {
      function visible(el) {
        try {
          const style = window.getComputedStyle(el);
          if (style && (style.visibility === 'hidden' || style.display === 'none' || parseFloat(style.opacity || 1) === 0)) return false;
        } catch(e){ }
        const rect = el.getBoundingClientRect();
        return rect.width > 2 && rect.height > 2;
      }
      const out = {ordered: [], headings: [], anchors: [], images: [], jsonld: []};
      document.querySelectorAll('script[type="application/ld+json"]').forEach(s => {
        try { out.jsonld.push(JSON.parse(s.textContent)); } catch(e){ out.jsonld.push({raw: s.textContent.slice(0,500)}); }
      });

      function xpathOf(el){
        if(!el) return '';
        const parts = [];
        while(el && el.nodeType === 1 && el.tagName.toLowerCase() !== 'html'){
          let ix = 1;
          let sib = el.previousElementSibling;
          while(sib){ if (sib.tagName === el.tagName) ix++; sib = sib.previousElementSibling; }
          parts.unshift(el.tagName.toLowerCase() + (ix>1 ? '['+ix+']' : ''));
          el = el.parentElement;
        }
        return parts.join('/');
      }

      const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_ELEMENT, null, false);
      while(walker.nextNode()){
        const el = walker.currentNode;
        const tag = el.tagName.toLowerCase();
        if (!visible(el)) continue;
        const text = (el.innerText || '').trim();
        // anchors
        if (tag === 'a' && el.href) out.anchors.push(el.getAttribute('href'));
        // images
        if (tag === 'img' && el.src) { out.images.push({src: new URL(el.getAttribute('src') || el.src, base_url).href, alt: el.alt || el.getAttribute('title') || ''}); }
        // headings
        if (/^h[1-6]$/.test(tag) && text) {
          out.headings.push({tag: tag, text: text, xpath: xpathOf(el)});
          out.ordered.push({type: 'heading', tag: tag, text: text, xpath: xpathOf(el), fontSize: window.getComputedStyle(el).fontSize});
          continue;
        }
        const role = el.getAttribute('role') || '';
        if ((role && role.toLowerCase().includes('heading')) && text) {
          out.headings.push({tag: 'aria-heading', text: text, xpath: xpathOf(el)});
          out.ordered.push({type: 'heading', tag: 'aria-heading', text: text, xpath: xpathOf(el), fontSize: window.getComputedStyle(el).fontSize});
          continue;
        }
        try {
          const cs = window.getComputedStyle(el);
          const fs = parseFloat((cs.fontSize || '0').replace('px','')) || 0;
          const weight = cs.fontWeight || '';
          if ((fs >= 20 || /bold|700|800/.test(weight)) && text.length>1 && text.length<400) {
            out.ordered.push({type: 'visual', text: text, xpath: xpathOf(el), fontSize: cs.fontSize, fontWeight: cs.fontWeight});
            continue;
          }
        } catch(e){}
        if ((tag === 'p' || tag === 'li' || tag === 'td' || tag === 'th') && text) {
          out.ordered.push({type: 'text', tag: tag, text: text, xpath: xpathOf(el)});
        }
      }
      return out;
    }
    """
    try:
        data = await page.evaluate(js, base_url)
    except Exception:
        logger.debug("page.evaluate structure extraction failed")
        return None

    # Build sections from ordered nodes
    ordered = data.get('ordered', [])
    sections = []
    current_heading = None
    for item in ordered:
        itype = item.get('type')
        if itype == 'heading':
            current_heading = {"heading": item.get('text'), "xpath": item.get('xpath'), "items": [], "meta": {"fontSize": item.get('fontSize')}}
            sections.append(current_heading)
        else:
            if current_heading is None:
                current_heading = {"heading": "General", "xpath": "", "items": [], "meta": {}}
                sections.append(current_heading)
            current_heading['items'].append({"type": itype, "text": item.get('text'), "xpath": item.get('xpath'), "meta": {"fontSize": item.get('fontSize', "")}})

    flat_sections = []
    for s in sections:
        flat_sections.append({
            "heading": s.get('heading'),
            "text": ' '.join([it.get('text') for it in s.get('items', []) if it.get('text')]),
            "items": s.get('items', []),
            "xpath": s.get('xpath', ''),
            "meta": s.get('meta', {})
        })

    return {
        "headings": data.get('headings', []),
        "paragraphs": [],
        "lists": [],
        "tables": [],
        "jsonld": data.get('jsonld', []),
        "anchors": data.get('anchors', []),
        "images": data.get('images', []),
        "sections": flat_sections,
        "ordered_nodes": ordered
    }


def chunk_sections_for_embeddings(sections, max_chars=1000, overlap=200):
    chunks = []
    for sec_index, sec in enumerate(sections):
        heading = sec.get('heading') or 'General'
        text = (sec.get('text') or '').strip()
        if not text:
            continue
        start = 0
        while start < len(text):
            end = start + max_chars
            if end >= len(text):
                piece = text[start:].strip()
                start = len(text)
            else:
                split_at = text.rfind('. ', start, end)
                if split_at == -1:
                    split_at = text.rfind(' ', start, end)
                if split_at <= start:
                    split_at = end
                piece = text[start:split_at+1].strip()
                start = max(split_at + 1 - overlap, split_at + 1)
            if not piece:
                continue
            chunk_meta = {
                'heading': heading,
                'section_index': sec_index,
                'section_xpath': sec.get('xpath', ''),
                'fontSize': sec.get('meta', {}).get('fontSize')
            }
            chunks.append({'text': piece, 'meta': chunk_meta})
    return chunks


async def detect_and_ocr_hero(page, session):
    """Take a screenshot of the top region (hero) and run OCR to catch visual headings/taglines."""
    try:
        # compute viewport size
        dims = await page.evaluate("() => ({w: Math.max(document.documentElement.clientWidth, window.innerWidth||0), h: Math.max(document.documentElement.clientHeight, window.innerHeight||0)})")
        w = int(dims.get('w', 1024))
        h = int(dims.get('h', 600))
        clip_h = int(h * 0.38)  # top ~38% as heuristic for hero
        # ensure clip dimensions reasonable
        if clip_h < 80:
            return ''
        tmp_path = os.path.join(tempfile.gettempdir(), f"hero_{int(time.time())}.png")
        try:
            await page.screenshot(path=tmp_path, clip={'x': 0, 'y': 0, 'width': w, 'height': clip_h})
        except Exception:
            # fallback: full page screenshot crop
            await page.screenshot(path=tmp_path, full_page=True)
        # read bytes and OCR
        with open(tmp_path, 'rb') as f:
            b = f.read()
        text = await extract_text_from_image_bytes(b)
        try:
            os.unlink(tmp_path)
        except: pass
        return text
    except Exception:
        logger.exception('hero OCR failed')
        return ''


# ---------------- CRAWLER ----------------
class AsyncCrawler:
    def __init__(self, start_url, max_depth=3, max_pages=500, concurrency=4):
        self.start_url = start_url
        self.max_depth = max_depth
        self.max_pages = max_pages
        self.concurrency = concurrency
        self.parsed_start = urlparse(start_url)
        self.base_domain = self.parsed_start.netloc
        self.seen_urls = set()
        self.results = []
        self.chunks = []  # global collected chunks (debug/indexing)
        self.url_queue = asyncio.Queue()
        self.domain_last_request = defaultdict(lambda: 0.0)
        self.seen_hashes = set()
        self._checkpoint_loaded = False

    async def load_checkpoint(self):
        if os.path.exists(CHECKPOINT_FILE):
            try:
                with open(CHECKPOINT_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    self.results = data.get("results", [])
                    queued = data.get("queue", [])
                    for entry in queued:
                        await self.url_queue.put((entry["url"], entry["depth"]))
                    self.seen_urls = set(data.get("seen_urls", []))
                    self.seen_hashes = set(data.get("seen_hashes", []))
                    logger.info(f"Loaded checkpoint: {len(self.results)} results, {self.url_queue.qsize()} queued")
                    self._checkpoint_loaded = True
            except Exception:
                logger.exception("Failed to load checkpoint")

    async def save_checkpoint(self):
        try:
            q = []
            while not self.url_queue.empty():
                q.append(await self.url_queue.get())
            for item in q:
                await self.url_queue.put(item)
            payload = {
                "results": self.results,
                "queue": [{"url": u, "depth": d} for (u, d) in q],
                "seen_urls": list(self.seen_urls),
                "seen_hashes": list(self.seen_hashes)
            }
            with open(CHECKPOINT_FILE, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            logger.info("Checkpoint saved.")
        except Exception:
            logger.exception("failed saving checkpoint")

    async def politeness_wait(self, host):
        now = time.time()
        last = self.domain_last_request[host]
        delay = POLITE_DELAY_PER_DOMAIN
        wait_for = max(0, last + delay - now)
        if wait_for > 0:
            await asyncio.sleep(wait_for)
        self.domain_last_request[host] = time.time()

    async def fetch_and_extract_pdf(self, session, url):
        try:
            b = await safe_get_bytes(session, url)
            if b:
                t = await extract_text_from_pdf_bytes(b)
                return t
        except Exception:
            logger.exception("fetch_and_extract_pdf failed for %s", url)
        return None

    async def worker(self, browser_context, session: aiohttp.ClientSession):
        while len(self.results) < self.max_pages:
            try:
                url, depth = await asyncio.wait_for(self.url_queue.get(), timeout=2.0)
            except asyncio.TimeoutError:
                break
            try:
                norm = url.rstrip("/")
                if norm in self.seen_urls or depth > self.max_depth:
                    continue
                self.seen_urls.add(norm)

                parsed = urlparse(norm)
                host = parsed.netloc
                await self.politeness_wait(host)

                # Quick handle: direct PDF
                if parsed.path.lower().endswith(".pdf"):
                    logger.info(f"Direct PDF URL encountered: {norm}. Fetching via HTTP.")
                    t = await self.fetch_and_extract_pdf(session, norm)
                    rec = {
                        "url": norm,
                        "final_url": norm,
                        "title": os.path.basename(parsed.path),
                        "text": clean(t or ""),
                        "sections": [],
                        "pdf_texts": [{"url": norm, "text": t or ""}] if t else [],
                        "images_ocr": [],
                        "xhr": [],
                        "content_hash": compute_hash(clean(t or "")),
                        "html": ""
                    }
                    if rec["content_hash"] not in self.seen_hashes and rec["text"]:
                        self.seen_hashes.add(rec["content_hash"])
                        self.results.append(rec)
                        logger.info(f"Collected {len(self.results)} (pdf): {norm}")
                    continue

                page = await browser_context.new_page()
                await page.set_extra_http_headers({"User-Agent": USER_AGENT})

                captured_xhr = []
                def _on_response(resp):
                    try:
                        captured_xhr.append({
                            "url": resp.url,
                            "status": getattr(resp, "status", None),
                            "resource_type": getattr(resp.request, "resource_type", None)
                        })
                    except Exception:
                        pass

                page.on("response", _on_response)

                try:
                    # HEAD check for content-type
                    try:
                        head_ok = False
                        async with session.head(norm, timeout=ClientTimeout(total=3), allow_redirects=True) as head_resp:
                            if head_resp.status == 200:
                                ctype = head_resp.headers.get("content-type", "").lower()
                                if "application/pdf" in ctype:
                                    head_ok = True
                                    logger.info(f"HEAD indicates PDF for {norm}. Fetching directly.")
                        if head_ok:
                            t = await self.fetch_and_extract_pdf(session, norm)
                            rec = {
                                "url": norm,
                                "final_url": norm,
                                "title": os.path.basename(urlparse(norm).path),
                                "text": clean(t or ""),
                                "sections": [],
                                "pdf_texts": [{"url": norm, "text": t or ""}] if t else [],
                                "images_ocr": [],
                                "xhr": captured_xhr,
                                "content_hash": compute_hash(clean(t or "")),
                                "html": ""
                            }
                            if rec["content_hash"] not in self.seen_hashes and rec["text"]:
                                self.seen_hashes.add(rec["content_hash"])
                                self.results.append(rec)
                                logger.info(f"Collected {len(self.results)} (pdf head): {norm}")
                            await page.close()
                            continue
                    except Exception:
                        pass

                    try:
                        await page.goto(norm, wait_until="load", timeout=NAV_TIMEOUT_MS)
                    except PlaywrightTimeoutError:
                        try:
                            await page.goto(norm, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
                        except Exception:
                            logger.debug(f"goto fallback failed for {norm}")
                    except PlaywrightError as e:
                        msg = str(e)
                        if "Download is starting" in msg or "download" in msg.lower() or norm.lower().endswith('.pdf'):
                            try:
                                async with browser_context.expect_download(timeout=5000) as dl_info:
                                    await page.goto(norm, timeout=10000)
                                download = await dl_info.value
                                suggested = download.suggested_filename or os.path.basename(urlparse(norm).path) or "file.pdf"
                                save_dir = "downloads"
                                os.makedirs(save_dir, exist_ok=True)
                                save_path = os.path.join(save_dir, suggested)
                                await download.save_as(save_path)
                                logger.info(f"Saved download to {save_path}")
                                with open(save_path, "rb") as f:
                                    b = f.read()
                                t = await extract_text_from_pdf_bytes(b)
                                rec = {
                                    "url": norm,
                                    "final_url": norm,
                                    "title": suggested,
                                    "text": clean(t or ""),
                                    "sections": [],
                                    "pdf_texts": [{"url": norm, "text": t or ""}] if t else [],
                                    "images_ocr": [],
                                    "xhr": captured_xhr,
                                    "content_hash": compute_hash(clean(t or "")),
                                    "html": ""
                                }
                                if rec["content_hash"] not in self.seen_hashes and rec["text"]:
                                    self.seen_hashes.add(rec["content_hash"])
                                    self.results.append(rec)
                                    logger.info(f"Collected {len(self.results)} (download): {norm}")
                                await page.close()
                                continue
                            except Exception:
                                logger.debug(f"download handling fallback failed for {norm}: {e}")
                        else:
                            logger.debug("Playwright navigation error for %s: %s", norm, e)

                    # interact & render
                    CLICK_SELECTORS = [
                        '[aria-expanded="false"]', '[data-toggle="collapse"]', '.accordion .accordion-button',
                        '.accordion-button', '.collapse-button', '.show-more', '.read-more', '.morelink', '.tab',
                        '.nav-link', 'button'
                    ]
                    for sel in CLICK_SELECTORS:
                        try:
                            elems = await page.query_selector_all(sel)
                            for e in elems:
                                try:
                                    visible = await e.is_visible()
                                    if not visible:
                                        continue
                                    try:
                                        await e.click(timeout=2000)
                                    except:
                                        try:
                                            await page.evaluate("(el)=>el.click()", e)
                                        except: pass
                                    await asyncio.sleep(0.05)
                                except: pass
                        except: pass

                    for _ in range(10):
                        await page.evaluate("window.scrollTo(0, document.body.scrollHeight);")
                        await asyncio.sleep(SCROLL_PAUSE)
                        try:
                            new_height = await page.evaluate("() => document.body.scrollHeight")
                        except:
                            new_height = None
                        if not new_height:
                            break

                    await asyncio.sleep(WAIT_AFTER_RENDER)

                    html = await page.content()
                    title = clean(await page.title())
                    final_url = page.url

                    # Prefer browser-based structured extraction
                    structured = await extract_page_structure(page, norm) or parse_html_structured(html, norm)

                    # Hero OCR fallback: screenshot top area and OCR
                    hero_text = ''
                    try:
                        hero_text = await detect_and_ocr_hero(page, session)
                        if hero_text:
                            hero_text = clean(hero_text)
                            # if useful, prepend as a section
                            if hero_text and (not structured.get('sections') or structured.get('sections')[0].get('heading','').lower()!='hero'):
                                structured['sections'].insert(0, {'heading': 'Hero', 'text': hero_text, 'items': [], 'xpath': '', 'meta': {}})
                    except Exception:
                        logger.debug('hero ocr step failed')

                    # Build combined text from ordered sections (preserves context)
                    combined_text = '\n'.join([s.get('heading','') + '\n' + (s.get('text') or '') for s in structured.get('sections', [])])

                    # Download PDFs referenced on page (anchors)
                    pdf_texts = []
                    anchors = structured.get('anchors', []) or []
                    for a in anchors:
                        try:
                            if not a:
                                continue
                            p_abs = urljoin(norm, a)
                            if p_abs.lower().endswith('.pdf'):
                                b = await safe_get_bytes(session, p_abs)
                                if b:
                                    t = await extract_text_from_pdf_bytes(b)
                                    if t:
                                        pdf_texts.append({"url": p_abs, "text": t})
                                        combined_text += '\n' + t
                        except Exception:
                            logger.debug("pdf anchor extraction fail", exc_info=True)

                    # Images OCR (explicit images)
                    images_ocr = []
                    for img in structured.get('images', []):
                        src = img.get('src')
                        if not src:
                            continue
                        try:
                            b = await safe_get_bytes(session, src)
                            if b:
                                txt = await extract_text_from_image_bytes(b)
                                if txt:
                                    images_ocr.append({"url": src, "alt": img.get('alt'), "text": txt})
                                    combined_text += '\n' + txt
                        except Exception:
                            logger.debug("image OCR failure", exc_info=True)

                    content_hash = compute_hash(clean(combined_text), json.dumps(captured_xhr, ensure_ascii=False))

                    if content_hash in self.seen_hashes:
                        logger.debug(f"duplicate content (hash) skip {norm}")
                        await page.close()
                        continue
                    self.seen_hashes.add(content_hash)

                    # Prepare chunks per section for downstream indexing
                    chunks = chunk_sections_for_embeddings(structured.get('sections', []))
                    # attach page_url to chunk metadata
                    for c in chunks:
                        c['meta']['page_url'] = norm
                    # add to global chunk list (optional - for debug or immediate indexing)
                    self.chunks.extend(chunks)

                    rec = {
                        "url": norm,
                        "final_url": final_url,
                        "title": title,
                        "text": clean(combined_text),
                        "sections": structured.get('sections', []),
                        "pdf_texts": pdf_texts,
                        "images_ocr": images_ocr,
                        "xhr": captured_xhr,
                        "content_hash": content_hash,
                        "html": html,
                        "chunks": chunks
                    }
                    self.results.append(rec)
                    logger.info(f"Collected {len(self.results)}: {norm}")

                    # queue same-domain anchors
                    for a in anchors or []:
                        if not a or a.startswith(("mailto:", "tel:", "javascript:")):
                            continue
                        try:
                            full = urljoin(norm, a)
                            parsed_full = urlparse(full)
                            if parsed_full.netloc == self.base_domain:
                                norm_full = full.split('#')[0].rstrip('/')
                                if norm_full not in self.seen_urls:
                                    await self.url_queue.put((norm_full, depth + 1))
                        except Exception:
                            pass

                    await page.close()

                    # checkpoint occasionally
                    if len(self.results) % 20 == 0:
                        await self.save_checkpoint()

                except Exception:
                    logger.exception(f"[Error crawling inner] {norm}")
                    try:
                        await page.close()
                    except:
                        pass
                    continue

            except Exception:
                logger.exception(f"[Error crawling] {url if 'url' in locals() else 'unknown'}")
                try:
                    if 'page' in locals():
                        try:
                            await page.close()
                        except:
                            pass
                except:
                    pass
                continue

    async def run(self):
        async with aiohttp.ClientSession(headers={"User-Agent": USER_AGENT}) as session:
            await self.load_checkpoint()
            if self.url_queue.empty():
                await self.url_queue.put((self.start_url, 0))

            async with async_playwright() as pw:
                browser = await pw.chromium.launch(headless=True)
                context = await browser.new_context(user_agent=USER_AGENT, ignore_https_errors=True)
                workers = [asyncio.create_task(self.worker(context, session)) for _ in range(self.concurrency)]
                await asyncio.gather(*workers)
                await context.close()
                await browser.close()

        await self.save_outputs()

    async def save_outputs(self):
        with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
            json.dump(self.results, f, ensure_ascii=False, indent=2)
        # Save chunks debug file
        with open('chunks_debug.json', 'w', encoding='utf-8') as f:
            json.dump(self.chunks, f, ensure_ascii=False, indent=2)
        with open(OUTPUT_TEXT, "w", encoding="utf-8") as f:
            for p in self.results:
                f.write(f"\n--- PAGE: {p.get('final_url') or p.get('url')} ---\n")
                if p.get('title'):
                    f.write(f"Title: {p.get('title')}\n")
                f.write((p.get('text') or '') + "\n")
                for pdf in p.get('pdf_texts', []):
                    f.write(f"[PDF: {pdf.get('url')}]\n{pdf.get('text')}\n")
                for ocr in p.get('images_ocr', []):
                    f.write(f"[Image OCR: {ocr.get('url')}]\n{ocr.get('text')}\n")
        logger.info("Saved outputs to disk.")


# ---------------- MAIN ----------------
def main():
    crawler = AsyncCrawler(START_URL, max_depth=MAX_DEPTH, max_pages=MAX_PAGES, concurrency=CONCURRENCY)
    try:
        asyncio.run(crawler.run())
        logger.info("Crawl finished.")
    except KeyboardInterrupt:
        logger.warning("Interrupted by user. Saving checkpoint...")
        try:
            asyncio.run(crawler.save_checkpoint())
        except Exception:
            logger.exception("saving checkpoint after interrupt failed")
    except Exception:
        logger.exception("fatal error in main")


if __name__ == "__main__":
    main()
