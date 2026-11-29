"""Book Reading Helper - personal, local, desktop-only.

Run:  python app.py   (opens http://127.0.0.1:8765 in your browser)
"""
import json
import math
import os
import queue
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from pathlib import Path

import fitz  # PyMuPDF
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel

BASE = Path(__file__).parent
DATA = BASE / "data" / "books"
DATA.mkdir(parents=True, exist_ok=True)
ENV_FILE = BASE / ".env"
PORT = 8765


# ---------------------------------------------------------------- settings
def load_env():
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()
DEFAULT_MODEL = "opencode-go/deepseek-v4.1-flash"
MODEL = os.environ.get("BOOK_HELPER_MODEL", DEFAULT_MODEL).strip()
OCWORK = BASE / ".ocwork"
AI_TIMEOUT = 300
_MODELS_CACHE = {"t": 0.0, "v": []}

# OpenRouter
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "").strip()
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1/chat/completions"

READER = (
    "The reader is a non-native English speaker who mostly reads self-development "
    "and human-psychology books. Use plain, everyday English (short sentences, common "
    "words). Be concise. Light markdown only: **bold**, '- ' bullets, '1.' lists. "
    "No preamble, no closing remarks."
)

# ---------------------------------------------------------------- opencode
def find_opencode():
    exe = Path(os.environ.get("APPDATA", "")) / "npm" / "node_modules" / "@opencode" / "cli" / "bin" / "opencode.exe"
    if exe.exists():
        return str(exe)
    return shutil.which("opencode")


def oc_prefix():
    exe = find_opencode()
    if not exe:
        return None
    if exe.lower().endswith((".cmd", ".bat")):
        return ["cmd", "/c", exe]  # CreateProcess cannot spawn a .cmd/.bat directly
    return [exe]


def sanitize_title(s):
    s = re.sub(r"[^A-Za-z0-9 ,._'-]", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" ._-")
    return s[:80] or "Book Helper"


def ensure_oc_config():
    # Project-local OpenCode config in a dedicated work dir, so the app never
    # touches the user's global config. The bookhelper agent runs with every
    # tool denied (PDF text is untrusted input) and a clean reading persona.
    OCWORK.mkdir(parents=True, exist_ok=True)
    cfg = {
        "$schema": "https://opencode.ai/config.json",
        "permissions": [{"action": "*", "resource": "*", "effect": "deny"}],
        "agents": {
            "bookhelper": {
                "description": "Book Reading Helper text assistant (no tools, text-only answers)",
                "mode": "primary",
                "steps": 4,
                "system": READER,
                "permissions": [{"action": "*", "resource": "*", "effect": "deny"}],
            }
        },
    }
    (OCWORK / "opencode.jsonc").write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
    )


ensure_oc_config()


PROMPTS = {
    "analogy": (
        "Help the reader understand the text through analogy.\n"
        "1. Give ONE main analogy from everyday life (home, food, travel, sports, money, "
        "school - something universal). Map it clearly: 'X in the book = Y in the analogy'.\n"
        "2. Add ONE short second analogy from a different area.\n"
        "3. One line: where the analogy stops being accurate.\n"
        "Keep the whole answer under 180 words."
    ),
    "core": (
        "State the core message of the text in ONE sentence of at most 25 words. "
        "Then, on a new line, give 3 keywords separated by ' · '. Nothing else."
    ),
    "simplify": (
        "Rewrite the text in simple English (about CEFR B1 level) WITHOUT changing the "
        "meaning, tone or any claim. Rules: split long sentences, replace rare words and "
        "idioms with common ones, keep the author's logic and order, do not add or remove "
        "ideas, do not summarize. Then add 'Hard words:' with up to 5 difficult words from "
        "the ORIGINAL text, each with a simple meaning in a few words."
    ),
    "steps": (
        "Convert the idea in the text into a real-life action plan.\n"
        "- **Idea in one line**\n"
        "- 3 to 6 concrete steps. Each step starts with a verb and says WHEN/WHERE to do it "
        "(e.g. 'After breakfast, ...'). Use specific, observable actions, not vague advice.\n"
        "- **Start today (5 minutes):** one tiny first action.\n"
        "- **Check yourself:** one question to ask at the end of the week.\n"
        "If the text is only an opinion or story, extract the practical lesson. "
        "Do not invent claims the text does not support."
    ),
}


# ---------------------------------------------------------------- parsing
def clean_block(t: str) -> str:
    t = t.replace("\u00ad", "")
    t = re.sub(r"(\w)-\n(\w)", r"\1\2", t)  # fix hyphenated line breaks
    t = re.sub(r"\s*\n\s*", " ", t)
    return re.sub(r"[ \t]+", " ", t).strip()


def page_text(page) -> str:
    blocks = page.get_text("blocks", sort=True)
    paras = []
    for b in blocks:
        if b[6] != 0:  # skip image blocks
            continue
        t = clean_block(b[4])
        if t and not re.fullmatch(r"\d{1,4}", t):  # drop bare page numbers
            paras.append(t)
    return "\n\n".join(paras)


def wc(t: str) -> int:
    return len(t.split())


def build_chapters(toc, pages):
    n = len(pages)
    lv1 = [t for t in toc if t[0] == 1]
    use = lv1 if len(lv1) >= 3 else [t for t in toc if t[0] <= 2]
    starts = {}
    for _, title, p in use:
        p = max(1, min(n, p))
        starts.setdefault(p, title.strip() or f"Page {p}")
    if not starts:  # no outline: chunks of 20 pages
        for i, p in enumerate(range(1, n + 1, 20), 1):
            starts[p] = f"Section {i} (p.{p})"
    elif min(starts) > 1:
        starts[1] = "Front matter"
    ps = sorted(starts)
    chapters = []
    for i, s in enumerate(ps):
        e = (ps[i + 1] - 1) if i + 1 < len(ps) else n
        words = sum(wc(pages[j - 1]) for j in range(s, e + 1))
        chapters.append({"title": starts[s], "start": s, "end": e, "words": words})
    return chapters


def bdir(book_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{8}", book_id):
        raise HTTPException(400, "bad id")
    d = DATA / book_id
    if not d.exists():
        raise HTTPException(404, "book not found")
    return d


def load_meta(book_id):
    return json.loads((bdir(book_id) / "meta.json").read_text(encoding="utf-8"))


def save_meta(book_id, meta):
    (bdir(book_id) / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")


def load_pages(book_id):
    return json.loads((bdir(book_id) / "pages.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------- AI
def is_openrouter_model(model: str) -> bool:
    return model.lower().startswith("openrouter/")


def openrouter_stream(message: str):
    """Stream a chat completion from the OpenRouter REST API (stdlib only)."""
    if not OPENROUTER_API_KEY:
        yield (
            "\n\n⚠ No OpenRouter API key. Add `OPENROUTER_API_KEY=sk-or-...` to the .env "
            "file next to app.py and restart."
        )
        return
    payload = {
        "model": MODEL,
        "messages": [{"role": "user", "content": message}],
        "stream": True,
    }
    req = urllib.request.Request(
        OPENROUTER_BASE_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {OPENROUTER_API_KEY}",
            "Content-Type": "application/json",
            "HTTP-Referer": "http://127.0.0.1:8765",
            "X-Title": "Book Helper",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=AI_TIMEOUT) as resp:
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[len("data:"):].strip()
                if data == "[DONE]":
                    break
                try:
                    ev = json.loads(data)
                except Exception:
                    continue
                choices = ev.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                content = delta.get("content") or ""
                if content:
                    yield content
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:600]
        yield f"\n\n⚠ OpenRouter error {e.code}: {body}"
    except Exception as e:
        yield f"\n\n⚠ OpenRouter request failed: {e}"


def stream_ai(message: str, title: str = ""):
    if is_openrouter_model(MODEL):
        yield from openrouter_stream(message)
        return
    prefix = oc_prefix()
    if prefix is None:
        yield "\n\n⚠ OpenCode not found. Install it from https://opencode.ai and make sure `opencode` is on PATH."
        return
    args = prefix + ["run", "--format", "json", "--archived", "--agent", "bookhelper"]
    if MODEL:
        args += ["--model", MODEL]
    args += ["--title", sanitize_title(title) or "Book Helper"]
    try:
        proc = subprocess.Popen(
            args, cwd=str(OCWORK), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=dict(os.environ),
            creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0),
        )
    except FileNotFoundError:
        yield "\n\n⚠ OpenCode not found on PATH."
        return

    q = queue.Queue()

    def drain(pipe, tag):
        try:
            for line in iter(pipe.readline, b""):
                q.put((tag, line))
        finally:
            q.put((tag, None))

    threading.Thread(target=drain, args=(proc.stdout, "out"), daemon=True).start()
    threading.Thread(target=drain, args=(proc.stderr, "err"), daemon=True).start()

    try:
        proc.stdin.write(message.encode("utf-8"))
    except Exception:
        pass
    try:
        proc.stdin.close()
    except Exception:
        pass

    open_pipes = 2
    errored = False
    err_lines = []
    deadline = time.time() + AI_TIMEOUT
    while open_pipes:
        try:
            tag, line = q.get(timeout=max(0.1, deadline - time.time()))
        except queue.Empty:
            proc.kill()
            yield "\n\n⚠ OpenCode took too long; the request was cancelled."
            return
        if line is None:
            open_pipes -= 1
            continue
        if tag == "err":
            err_lines.append(line.decode("utf-8", "replace").rstrip())
            err_lines = err_lines[-50:]
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        t = ev.get("type")
        if t == "text":
            yield ev.get("part", {}).get("text", "")
        elif t == "error":
            err = ev.get("error", {})
            errored = True
            yield "\n\n⚠ " + (err.get("message") or json.dumps(err))

    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    if not errored and proc.returncode != 0:
        detail = " ".join(err_lines)[-600:]
        yield f"\n\n⚠ OpenCode exited with code {proc.returncode}. {detail}"


# ---------------------------------------------------------------- API
app = FastAPI()


@app.get("/")
def index():
    return FileResponse(BASE / "index.html")


@app.get("/fonts/{path:path}")
def font(path: str):
    decoded = urllib.parse.unquote(path).lstrip("/\\")
    fonts_dir = (BASE / "fonts").resolve()
    target = (fonts_dir / decoded).resolve()
    if not str(target).startswith(str(fonts_dir)):
        raise HTTPException(400, "invalid path")
    if not target.is_file():
        filename = Path(decoded).name
        matches = [p for p in fonts_dir.rglob(filename) if p.is_file()]
        if matches:
            target = matches[0].resolve()
        else:
            raise HTTPException(404, "font not found")
    return FileResponse(target, media_type="font/ttf" if target.suffix.lower() in (".ttf", ".otf") else None)


@app.get("/api/status")
def status():
    backend = "openrouter" if is_openrouter_model(MODEL) else "opencode"
    return {
        "has_opencode": find_opencode() is not None,
        "has_openrouter": bool(OPENROUTER_API_KEY),
        "backend": backend,
        "model": MODEL,
    }


OPENROUTER_FREE_MODELS = [
    "openrouter/free",
    "openrouter/deepseek/deepseek-r1:free",
    "openrouter/deepseek/deepseek-chat-v3-0324:free",
    "openrouter/qwen/qwen3-235b-a22b:free",
    "openrouter/meta-llama/llama-3.3-70b-instruct:free",
    "openrouter/google/gemma-3-27b-it:free",
    "openrouter/mistralai/mistral-small-3.1-24b-instruct:free",
]


@app.get("/api/models")
def list_models():
    if _MODELS_CACHE["v"] and time.time() - _MODELS_CACHE["t"] < 300:
        return _MODELS_CACHE["v"]
    models = list(OPENROUTER_FREE_MODELS)
    prefix = oc_prefix()
    if prefix is not None:
        try:
            out = subprocess.run(
                prefix + ["models"], capture_output=True, timeout=30,
                creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0),
            )
            models += [l.strip() for l in out.stdout.decode("utf-8", "replace").splitlines() if l.strip()]
        except Exception:
            pass
    _MODELS_CACHE["v"] = models
    _MODELS_CACHE["t"] = time.time()
    return models


class ModelIn(BaseModel):
    model: str


@app.post("/api/model")
def set_model(b: ModelIn):
    global MODEL
    m = b.model.strip()
    if m and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/#-]{0,127}", m):
        raise HTTPException(400, "Invalid model id")
    MODEL = m or DEFAULT_MODEL
    if m:
        os.environ["BOOK_HELPER_MODEL"] = m
    else:
        os.environ.pop("BOOK_HELPER_MODEL", None)
    lines = []
    if ENV_FILE.exists():
        lines = [l for l in ENV_FILE.read_text(encoding="utf-8").splitlines()
                 if not l.startswith("BOOK_HELPER_MODEL=")]
    if m:
        lines.append(f"BOOK_HELPER_MODEL={m}")
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"ok": True, "model": MODEL}


@app.get("/api/books")
def list_books():
    out = []
    for d in sorted(DATA.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        m = d / "meta.json"
        if m.exists():
            meta = json.loads(m.read_text(encoding="utf-8"))
            out.append({k: meta[k] for k in ("id", "title", "pages", "words", "last_page")})
    return out


@app.post("/api/books")
async def upload(file: UploadFile = File(...)):
    if not file.filename.lower().endswith(".pdf"):
        raise HTTPException(400, "Please upload a PDF file.")
    book_id = uuid.uuid4().hex[:8]
    d = DATA / book_id
    d.mkdir(parents=True)
    pdf_path = d / "book.pdf"
    with open(pdf_path, "wb") as f:
        shutil.copyfileobj(file.file, f)
    try:
        doc = fitz.open(pdf_path)
        pages = [page_text(p) for p in doc]
        toc = doc.get_toc()
        title = (doc.metadata or {}).get("title") or Path(file.filename).stem
        doc.close()
    except Exception as e:
        shutil.rmtree(d, ignore_errors=True)
        raise HTTPException(400, f"Could not read this PDF: {e}")
    words = sum(wc(p) for p in pages)
    if words < 50 * max(1, len(pages)) * 0.2:
        warn = "This PDF has very little selectable text (probably scanned images). OCR is needed."
    else:
        warn = ""
    meta = {
        "id": book_id, "title": title.strip(), "pages": len(pages), "words": words,
        "last_page": 1, "chapters": build_chapters(toc, pages), "warning": warn,
    }
    (d / "pages.json").write_text(json.dumps(pages, ensure_ascii=False), encoding="utf-8")
    save_meta(book_id, meta)
    return meta


@app.get("/api/books/{book_id}")
def get_book(book_id: str):
    return load_meta(book_id)


@app.delete("/api/books/{book_id}")
def delete_book(book_id: str):
    shutil.rmtree(bdir(book_id))
    return {"ok": True}


@app.get("/api/books/{book_id}/page/{n}")
def get_page(book_id: str, n: int):
    pages = load_pages(book_id)
    if not 1 <= n <= len(pages):
        raise HTTPException(404, "page out of range")
    meta = load_meta(book_id)
    meta["last_page"] = n
    save_meta(book_id, meta)
    return {"page": n, "text": pages[n - 1]}


# ---- notes
class NoteIn(BaseModel):
    mode: str
    page: int
    source: str
    output: str


@app.post("/api/books/{book_id}/notes")
def add_note(book_id: str, n: NoteIn):
    f = bdir(book_id) / "notes.json"
    notes = json.loads(f.read_text(encoding="utf-8")) if f.exists() else []
    notes.append({**n.model_dump(), "ts": int(time.time())})
    f.write_text(json.dumps(notes, ensure_ascii=False), encoding="utf-8")
    return {"count": len(notes)}


@app.get("/api/books/{book_id}/notes.md")
def notes_md(book_id: str):
    f = bdir(book_id) / "notes.json"
    meta = load_meta(book_id)
    notes = json.loads(f.read_text(encoding="utf-8")) if f.exists() else []
    labels = {"analogy": "Analogy", "core": "Core message", "simplify": "Simpler words", "steps": "Action steps"}
    md = [f"# Notes: {meta['title']}\n"]
    for n in notes:
        src = n["source"].strip().replace("\n", " ")
        md.append(f"## {labels.get(n['mode'], n['mode'])} (p.{n['page']})\n> {src[:300]}\n\n{n['output']}\n")
    return PlainTextResponse("\n".join(md), media_type="text/markdown")


# ---- my rules (standing instructions fed into every AI request)
RULES_FILE = DATA.parent / "rules.json"
RULE_KEYS = ["analogy", "core", "simplify", "steps", "strategy"]


def load_rules():
    try:
        r = json.loads(RULES_FILE.read_text(encoding="utf-8"))
    except Exception:
        r = {}
    modes = r.get("modes", {}) if isinstance(r.get("modes"), dict) else {}
    return {"global": str(r.get("global", "")), "modes": {k: str(modes.get(k, "")) for k in RULE_KEYS}}


def rules_block(mode: str) -> str:
    r = load_rules()
    parts = []
    if r["global"].strip():
        parts.append("General rules:\n" + r["global"].strip())
    m = r["modes"].get(mode, "").strip()
    if m:
        parts.append("Extra rules for this action:\n" + m)
    if not parts:
        return ""
    return (
        "\n\nREADER'S STANDING RULES (written by the reader; follow them. They override the default "
        "style, length, tone and format above, but still do the task and never distort the book's "
        "meaning):\n" + "\n\n".join(parts)
    )


@app.get("/api/rules")
def get_rules():
    return load_rules()


@app.post("/api/rules")
def set_rules(b: dict):
    modes = b.get("modes", {}) if isinstance(b.get("modes"), dict) else {}
    out = {
        "global": str(b.get("global", ""))[:3000],
        "modes": {k: str(modes.get(k, ""))[:1500] for k in RULE_KEYS},
    }
    RULES_FILE.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    return {"ok": True}


# ---- language (English / Bangla / both)
LANG_RULES = {
    "en": "",
    "bn": (
        "\n\nOUTPUT LANGUAGE: Write the whole answer in Bangla (বাংলা) only. Use simple, natural, "
        "spoken-style standard Bangla that an everyday reader understands, not stiff or bookish "
        "translation. Keep the same structure and meaning. For key technical or psychology terms, "
        "write the Bangla term followed by the original English term in brackets, e.g. "
        "অভ্যাস (habit). For the 'Hard words' list, give each English word with its Bangla meaning."
    ),
    "both": (
        "\n\nOUTPUT LANGUAGE: Give the full answer in English first (as instructed above). Then add a "
        "line containing only '---', then a heading line '**বাংলা**', then the same answer in "
        "simple, natural, spoken-style Bangla (same structure and meaning, not a stiff translation). "
        "In the Bangla part, write key terms as Bangla followed by the English term in brackets, "
        "e.g. অভ্যাস (habit). For 'Hard words', give each English word with its Bangla meaning."
    ),
}


def lang_rule(lang: str) -> str:
    return LANG_RULES.get(lang, "")


# ---- AI actions
class AIIn(BaseModel):
    book_id: str
    mode: str
    text: str = ""
    page: int = 1
    lang: str = "en"


@app.post("/api/ai")
def ai(b: AIIn):
    if b.mode not in PROMPTS:
        raise HTTPException(400, "unknown mode")
    meta = load_meta(b.book_id)
    pages = load_pages(b.book_id)
    page_ctx = pages[b.page - 1] if 1 <= b.page <= len(pages) else ""
    text = b.text.strip() or page_ctx
    if not text:
        raise HTTPException(400, "No text to work with.")
    chap = next((c["title"] for c in meta["chapters"] if c["start"] <= b.page <= c["end"]), "")
    message = f"Task: {PROMPTS[b.mode]}{rules_block(b.mode)}{lang_rule(b.lang)}\n\n"
    message += f"Book: {meta['title']}\nChapter: {chap}\n"
    if b.text.strip() and page_ctx:
        message += f"\n(Page context for reference only):\n{page_ctx[:5000]}\n"
    message += f"\nTEXT TO WORK ON:\n{text[:12000]}"
    return StreamingResponse(stream_ai(message, f"{b.mode} p.{b.page}"), media_type="text/plain; charset=utf-8")


# ---- reading plan
class PlanIn(BaseModel):
    book_id: str
    days: int = 7
    wpm: int = 220
    from_page: int = 1
    lang: str = "en"


def make_plan(meta, pages, days, wpm, from_page):
    days = max(1, days)
    wpm = max(50, wpm)
    idx = range(max(1, from_page) - 1, len(pages))
    remaining = sum(wc(pages[i]) for i in idx)
    per_day = remaining / days
    plan, cur, acc, day = [], None, 0, 1
    for i in idx:
        w = wc(pages[i])
        if cur is None:
            cur = {"day": day, "from": i + 1, "to": i + 1, "words": 0}
        cur["to"] = i + 1
        cur["words"] += w
        acc += w
        if acc >= per_day * day and day < days:
            plan.append(cur)
            cur, day = None, day + 1
    if cur:
        plan.append(cur)
    for p in plan:
        p["minutes"] = round(p["words"] / wpm)
        p["chapters"] = [c["title"] for c in meta["chapters"]
                         if c["start"] <= p["to"] and c["end"] >= p["from"]][:3]
    return {
        "remaining_words": remaining,
        "remaining_pages": len(list(idx)),
        "total_hours": round(remaining / wpm / 60, 1),
        "minutes_per_day": math.ceil(remaining / wpm / days),
        "plan": plan,
    }


@app.post("/api/plan")
def plan(b: PlanIn):
    return make_plan(load_meta(b.book_id), load_pages(b.book_id), b.days, b.wpm, b.from_page)


@app.post("/api/strategy")
def strategy(b: PlanIn):
    meta = load_meta(b.book_id)
    p = make_plan(meta, load_pages(b.book_id), b.days, b.wpm, b.from_page)
    toc = "\n".join(f"- {c['title']} (p.{c['start']}-{c['end']}, {c['words']} words)"
                    for c in meta["chapters"][:60])
    message = (
        "Task: You are a speed-reading coach. Give a prioritized strategy to finish the book "
        "on time while keeping the key ideas. Include: (1) a 10-minute pre-read routine, "
        "(2) which chapters to read deeply vs skim vs skip, based on the contents list and what "
        "such books usually repeat, (3) a per-session routine (time blocks, one-line recap after "
        "each chapter), (4) tips for a non-native reader (do not stop for every unknown word; "
        "mark and review in batches), (5) what to do if falling behind. Max 300 words."
        f"{rules_block('strategy')}{lang_rule(b.lang)}"
    )
    message += (f"\n\nBook: {meta['title']}\nGoal: finish in {b.days} days at {b.wpm} words/min. "
                f"Needs about {p['minutes_per_day']} min/day.\nContents:\n{toc}")
    return StreamingResponse(stream_ai(message, f"strategy {b.days}d"), media_type="text/plain; charset=utf-8")


# ---------------------------------------------------------------- launch
def port_in_use():
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", PORT)) == 0


if __name__ == "__main__":
    url = f"http://127.0.0.1:{PORT}"
    if port_in_use():  # already running: just open it
        webbrowser.open(url)
    else:
        import uvicorn

        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
        uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
