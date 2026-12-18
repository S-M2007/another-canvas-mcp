"""Course files: which ones to fetch, where they live, and getting text or page images out of them."""
import io
import json
import re
import threading
import zipfile
from pathlib import Path
from xml.etree import ElementTree

import pypdfium2 as pdfium

from .store import html_to_text

MAX_FILE = 40 * 1024 * 1024
MAX_XML = 50 * 1024 * 1024
TEXT = {"txt", "md", "csv", "tex", "py", "c", "h", "cpp", "hpp", "java", "js", "ipynb", "json", "r", "rmd", "m", "s", "sql"}
HTML = {"html", "htm"}
READABLE = {"pdf", "docx", "pptx"} | TEXT | HTML
CHUNK = 6000  # characters per "page" for files that have no pages
_pdf_lock = threading.Lock()  # PDFium is not thread safe


def extension(meta):
    return Path(meta.get("display_name") or meta.get("filename") or "").suffix.lower().lstrip(".")


def skip_reason(meta):
    if meta.get("locked_for_user"):
        return "locked by the instructor"
    if extension(meta) not in READABLE:
        return "not a readable type"
    if (meta.get("size") or 0) > MAX_FILE:
        return "larger than 40 MB"
    return None


def version(meta):
    return f"{meta.get('updated_at') or meta.get('modified_at')}|{meta.get('size')}"


def _office(data, pattern, para, text):
    """Text of each matching XML part in a .docx or .pptx, in numeric order."""
    parts = []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        infos = [i for i in z.infolist() if re.fullmatch(pattern, i.filename)]
        if sum(i.file_size for i in infos) > MAX_XML:
            raise ValueError("document is too large when unpacked")
        infos.sort(key=lambda i: int((re.findall(r"\d+", i.filename) or ["0"])[-1]))
        for i in infos:
            root = ElementTree.fromstring(z.read(i))
            lines = ("".join(t.text or "" for t in p.iter(text)) for p in root.iter(para))
            parts.append("\n".join(line for line in lines if line.strip()))
    return parts


def chunks(text):
    return [text[i:i + CHUNK] for i in range(0, len(text), CHUNK)] or [""]


def extract(data, ext):
    """Return the text of each page."""
    if ext == "pdf":
        with _pdf_lock:
            doc = pdfium.PdfDocument(data)
            try:
                return [doc[i].get_textpage().get_text_bounded().replace("\r\n", "\n").strip() for i in range(len(doc))]
            finally:
                doc.close()
    if ext == "docx":
        w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        return chunks("\n".join(_office(data, r"word/document\.xml", w + "p", w + "t")))
    if ext == "pptx":
        a = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
        return _office(data, r"ppt/slides/slide\d+\.xml", a + "p", a + "t")
    text = data.decode("utf-8", errors="replace")
    if ext == "ipynb":
        cells = json.loads(text).get("cells", [])
        text = "\n\n".join(f"[{c.get('cell_type')}]\n" + "".join(c.get("source") or []) for c in cells)
    return chunks(html_to_text(text) if ext in HTML else text)


def render_page(path, page):
    """One PDF page as a PNG."""
    with _pdf_lock:
        doc = pdfium.PdfDocument(Path(path).read_bytes())
        try:
            if not 1 <= page <= len(doc):
                raise ValueError(f"This file has pages 1 to {len(doc)}.")
            p = doc[page - 1]
            image = p.render(scale=min(3.0, 1500 / max(p.get_size()))).to_pil()
        finally:
            doc.close()
    out = io.BytesIO()
    image.convert("RGB").quantize(64).save(out, "PNG", optimize=True)
    return out.getvalue()
