"""Knowledge-base management: list, view, upload and delete the documents Vision searches.

Every chunk keeps the shape the original ingestion used, so search_documents reads old and
new documents alike: id "<name>_page_<n>_chunk_<i>", metadata pdf_name / page / chunk_index.
New uploads also record kind, filename, size and added_at, and keep the original file in
files/<INDUSTRY>/ so it can be opened again.

All routes need a signed-in super-admin (see auth.py).
"""
import asyncio
import base64
import math
import mimetypes
import os
import re
import time
from pathlib import Path

import pymupdf  # type: ignore
import tiktoken  # type: ignore
from fastapi import APIRouter, Depends, File, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse
from openai import AsyncOpenAI  # type: ignore

from auth import require_user
from industry_config import DOCS_MAP

router = APIRouter(prefix="/kb")
client = AsyncOpenAI(api_key=os.getenv("OPENAI_API_KEY"))

FILES_DIR = Path(__file__).resolve().parent / "files"
MAX_BYTES = 25 * 1024 * 1024
KINDS = {
    ".pdf": "pdf",
    ".png": "image", ".jpg": "image", ".jpeg": "image", ".webp": "image",
    ".txt": "text", ".md": "text", ".csv": "text",
}
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
EMBED_MODEL = "text-embedding-3-large"  # must match embeddings.py, which embeds the questions
VISION_MODEL = os.getenv("KB_VISION_MODEL", "gpt-4.1")
CHUNK_TOKENS, OVERLAP = 800, 100

# How a PDF page is read:
#   text layer only          — born-digital pages: the text is exact, no OCR needed
#   text layer + its figures — pictures cover part of the page: OCR adds only what's inside them
#   OCR the whole page       — little or no text layer, or a full-page scan (whose text layer is
#                              usually the scanner's own weak OCR, so it's not trusted)
SCANNED_PAGE_CHARS = 30
FIGURE_COVER, SCAN_COVER = 0.10, 0.60  # share of the page covered by images
PDF_DPI = 200
MAX_PX = 2048  # OpenAI's high-detail limit on the long side
OCR_CONCURRENCY = 4

OCR_RULES = """You are an OCR engine. Transcribe exactly what is printed.
Rules:
- Copy every word, number, date, code, currency symbol and unit exactly as printed. Never round, convert, correct, translate or complete anything.
- If a character or word can't be read with certainty, write [illegible] in its place. Never guess.
- Keep the reading order: headings, paragraphs and lists in sequence, footnotes last.
- Tables: Markdown tables, one table row per line, every row and column kept, blank cells left blank. Repeat a merged header's text in each column it spans.
- Charts: the title, axis labels and legend, then each printed data label as "Label: value". Don't estimate values that aren't printed; if there are no data labels, describe the trend in one sentence and say the values aren't labelled.
- Photos, logos, signatures and stamps: one short line in square brackets, e.g. [Stamp: Received 12 Mar 2026], with any text in them.
- Output only the transcription: no preamble, no commentary."""
STRIPS_NOTE = ("The images are consecutive horizontal strips of ONE page, top to bottom, overlapping slightly. "
               "Transcribe the page once, in order, without repeating lines that appear in two strips.")
FIGURES_NOTE = ("This page's text layer is already extracted (below). Transcribe ONLY what is not in it: text and data "
                "inside pictures, scanned inserts, charts, diagrams and stamps. If there is nothing beyond the text layer, "
                "reply exactly NONE.\n\nText layer:\n")

_enc = None


def enc():
    # loaded on first use: tiktoken fetches its tables the first time it runs
    global _enc
    if _enc is None:
        _enc = tiktoken.get_encoding("cl100k_base")
    return _enc


def collection(origin: str):
    if origin not in DOCS_MAP:
        raise HTTPException(404, f"Unknown industry: {origin}")
    return DOCS_MAP[origin]


def safe_name(stem: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")[:100]


def file_for(origin: str, name: str, filename: str | None):
    """The original file behind a document, if it's on disk: uploads live in files/<INDUSTRY>/,
    the first bundled reports sit directly in files/."""
    for path in ([FILES_DIR / origin / filename] if filename else []) + [FILES_DIR / f"{name}.pdf"]:
        if path.is_file() and path.resolve().parent in (FILES_DIR.resolve(), (FILES_DIR / origin).resolve()):
            return path
    return None


def doc_meta(c, name: str):
    got = c.get(where={"pdf_name": name}, limit=1, include=["metadatas"])
    if not got["ids"]:
        raise HTTPException(404, f"No document named “{name}”")
    return got["metadatas"][0]


# ---------------- reading files ----------------

def split(text: str) -> list[str]:
    # tidy spaces but keep line breaks: they hold table rows and lists together
    text = re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t\r\f\v]+", " ", text)).strip()
    toks = enc().encode(text)
    if not toks:
        return []
    step = CHUNK_TOKENS - OVERLAP
    return [enc().decode(toks[i:i + CHUNK_TOKENS]) for i in range(0, max(len(toks) - OVERLAP, 1), step)]


def strips(page, zoom: float) -> list[str]:
    """The page as PNG data URLs, in overlapping 2:1 horizontal strips. OpenAI shrinks an image's
    short side to 768 px, so a whole A4 page would be read at ~90 dpi; a strip keeps ~190."""
    r = page.rect
    zoom = min(zoom, MAX_PX / max(r.width, 1))
    h = r.width / 2
    if r.height <= h * 1.4:
        clips = [r]
    else:
        ov = h * 0.12
        n = math.ceil((r.height - ov) / (h - ov))
        step = (r.height - h) / (n - 1)
        clips = [pymupdf.Rect(r.x0, r.y0 + i * step, r.x1, r.y0 + i * step + h) for i in range(n)]
    mat = pymupdf.Matrix(zoom, zoom)
    return [f"data:image/png;base64,{base64.b64encode(page.get_pixmap(matrix=mat, clip=c).tobytes('png')).decode()}"
            for c in clips]


def image_cover(page) -> float:
    area = abs(page.rect)
    if not area:
        return 0.0
    covered = sum(abs(pymupdf.Rect(i["bbox"]) & page.rect) for i in page.get_image_info())
    return min(covered / area, 1.0)


async def ocr(images: list[str], text_layer: str | None = None) -> str:
    prompt = OCR_RULES
    if len(images) > 1:
        prompt += "\n\n" + STRIPS_NOTE
    if text_layer is not None:
        prompt += "\n\n" + FIGURES_NOTE + text_layer
    res = await client.chat.completions.create(
        model=VISION_MODEL,
        temperature=0,
        messages=[{"role": "user", "content": [{"type": "text", "text": prompt}] + [
            # "high": the default ("auto") may read a page as a 512 px thumbnail
            {"type": "image_url", "image_url": {"url": u, "detail": "high"}} for u in images
        ]}],
    )
    return (res.choices[0].message.content or "").strip()


async def extract(kind: str, data: bytes, ext: str) -> list[tuple[int, str]]:
    """-> [(page number, text)]"""
    if kind == "text":
        return [(1, data.decode("utf-8", errors="replace"))]

    # jobs: page number -> (images, text layer or None); rendered now, read in parallel below
    pages, jobs = {}, {}
    try:
        doc = pymupdf.open(stream=data, filetype="pdf" if kind == "pdf" else ext[1:])
        for i, page in enumerate(doc, start=1):
            if kind == "image":
                w = pymupdf.Pixmap(data).width  # the picture's own pixels, not its print size
                jobs[i] = (strips(page, w / max(page.rect.width, 1)), None)
                continue
            text, cover = page.get_text(), image_cover(page)
            pages[i] = text
            if len(text.strip()) < SCANNED_PAGE_CHARS or cover >= SCAN_COVER:
                jobs[i] = (strips(page, PDF_DPI / 72), None)
            elif cover >= FIGURE_COVER:
                jobs[i] = (strips(page, PDF_DPI / 72), text)
    except Exception as e:
        if kind == "image":  # a format the renderer doesn't know: send the picture as it is
            url = f"data:{IMAGE_TYPES[ext]};base64,{base64.b64encode(data).decode()}"
            return [(1, await ocr([url]))]
        raise HTTPException(422, f"Couldn't read this PDF ({e})")

    gate = asyncio.Semaphore(OCR_CONCURRENCY)

    async def run(images, layer):
        async with gate:
            return await ocr(images, layer)

    results = await asyncio.gather(*(run(*job) for job in jobs.values()))
    for n, out in zip(jobs, results):
        layer = jobs[n][1]
        if layer is None:
            pages[n] = out
        elif out and out.upper() != "NONE":
            pages[n] = f"{layer}\n\n{out}"
    return sorted(pages.items())


async def embed(texts: list[str]) -> list[list[float]]:
    out = []
    for i in range(0, len(texts), 96):
        res = await client.embeddings.create(model=EMBED_MODEL, input=texts[i:i + 96])
        out += [d.embedding for d in res.data]
    return out


def summary(metas: list[dict], origin: str) -> list[dict]:
    docs = {}
    for m in metas:
        name = m["pdf_name"]
        d = docs.setdefault(name, {
            "name": name,
            "kind": m.get("kind", "pdf"),
            "filename": m.get("filename"),
            "size": m.get("size"),
            "added_at": m.get("added_at"),
            "chunks": 0,
            "pages": set(),
        })
        d["chunks"] += 1
        d["pages"].add(m.get("page"))
    out = []
    for d in docs.values():
        d["pages"] = len(d["pages"])
        path = file_for(origin, d["name"], d["filename"])
        d["has_file"] = path is not None
        if path and not d["filename"]:  # a bundled report from before uploads existed
            d["filename"], d["size"] = path.name, path.stat().st_size
        out.append(d)
    return sorted(out, key=lambda d: (-(d["added_at"] or 0), d["name"].lower()))


# ---------------- routes ----------------

@router.get("/{origin}/docs", dependencies=[Depends(require_user)])
def list_docs(origin: str):
    return {"docs": summary(collection(origin).get(include=["metadatas"])["metadatas"], origin)}


@router.get("/{origin}/docs/{name}/chunks", dependencies=[Depends(require_user)])
def doc_chunks(origin: str, name: str):
    got = collection(origin).get(where={"pdf_name": name}, include=["documents", "metadatas"])
    if not got["ids"]:
        raise HTTPException(404, f"No document named “{name}”")
    rows = [
        {"page": m.get("page"), "chunk": m.get("chunk_index", 0), "text": t}
        for t, m in zip(got["documents"], got["metadatas"])
    ]
    return {"name": name, "chunks": sorted(rows, key=lambda r: (r["page"] or 0, r["chunk"]))}


@router.get("/{origin}/docs/{name}/file", dependencies=[Depends(require_user)])
def doc_file(origin: str, name: str):
    meta = doc_meta(collection(origin), name)
    path = file_for(origin, name, meta.get("filename"))
    if not path:
        raise HTTPException(404, "The original file isn't stored for this document")
    return FileResponse(path, media_type=mimetypes.guess_type(path.name)[0] or "application/octet-stream",
                        content_disposition_type="inline", filename=path.name)


@router.delete("/{origin}/docs/{name}", dependencies=[Depends(require_user)])
def delete_doc(origin: str, name: str):
    c = collection(origin)
    meta = doc_meta(c, name)
    c.delete(where={"pdf_name": name})
    # only files this page uploaded are removed; the bundled reports in files/ stay put
    if meta.get("filename"):
        (FILES_DIR / origin / meta["filename"]).unlink(missing_ok=True)
    return {"deleted": name}


@router.post("/{origin}/docs", dependencies=[Depends(require_user)])
async def upload_doc(origin: str, file: UploadFile = File(...), replace: bool = False):
    c = collection(origin)
    ext = Path(file.filename or "").suffix.lower()
    kind = KINDS.get(ext)
    if not kind:
        raise HTTPException(415, f"Unsupported file type “{ext or file.filename}”. Use PDF, PNG, JPG, WEBP, TXT, MD or CSV.")
    name = safe_name(Path(file.filename).stem)
    if not name:
        raise HTTPException(400, "The file needs a name")
    data = await file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise HTTPException(413, f"Files can be up to {MAX_BYTES // (1024 * 1024)} MB")
    if not data:
        raise HTTPException(400, "The file is empty")

    old = await asyncio.to_thread(c.get, where={"pdf_name": name}, limit=1, include=["metadatas"])
    if old["ids"] and not replace:
        raise HTTPException(409, f"“{name}” is already in the knowledge base")

    # all the slow work happens before anything already stored is touched
    pages = await extract(kind, data, ext)
    chunks = [(p, i, t) for p, text in pages for i, t in enumerate(split(text))]
    if not chunks:
        raise HTTPException(422, "No readable text was found in this file")
    vectors = await embed([t for _, _, t in chunks])

    filename = f"{name}{ext}"
    base = {"pdf_name": name, "kind": kind, "filename": filename, "size": len(data), "added_at": int(time.time())}

    def store():
        folder = FILES_DIR / origin
        folder.mkdir(parents=True, exist_ok=True)
        (folder / filename).write_bytes(data)
        if old["ids"]:
            c.delete(where={"pdf_name": name})
            prev = old["metadatas"][0].get("filename")
            if prev and prev != filename:
                (folder / prev).unlink(missing_ok=True)
        c.add(
            ids=[f"{name}_page_{p}_chunk_{i}" for p, i, _ in chunks],
            embeddings=vectors,
            documents=[t for _, _, t in chunks],
            metadatas=[{**base, "page": p, "chunk_index": i} for p, i, _ in chunks],
        )

    await asyncio.to_thread(store)
    return {"doc": summary([{**base, "page": p} for p, _, _ in chunks], origin)[0]}
