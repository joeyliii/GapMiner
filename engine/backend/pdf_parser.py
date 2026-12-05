import base64
import io
import re
from typing import List
from pypdf import PdfReader
from .schemas import PageChunk, ParsedDocument

MAX_CHARS_PER_DOC = 15000
MAX_OCR_PAGES = 6
OCR_DPI = 150
OCR_JPEG_QUALITY = 80
_MAX_RENDER_PIXELS = 32_000_000
PRIORITY_HEADERS = re.compile(
    r"\b(abstract|introduction|discussion|limitations?|threats? to validity|future work|conclusion|concluding remarks)\b",
    re.IGNORECASE,
)


def _clean_text(raw: str) -> str:
    if not raw:
        return ""
    # Keep signs and line-end hyphens in the source used for citation checks.
    text = re.sub(r"[ \t]+", " ", raw)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _select_priority_text(pages: List[PageChunk], max_chars: int = MAX_CHARS_PER_DOC) -> str:
    """
    Prioritize Abstract/Introduction/Discussion/Limitations/Conclusion pages
    while preserving explicit [Page X] markers for LLM citation grounding.
    """
    if not pages:
        return ""

    full_parts = [f"[Page {p.page_num}]\n{p.text}" for p in pages]
    full_text = "\n\n".join(full_parts)
    if len(full_text) <= max_chars:
        return full_text

    # Score pages: first 2 pages, last 2 pages, and pages mentioning priority sections
    scored = []
    total = len(pages)
    for idx, p in enumerate(pages):
        score = 0
        if idx < 2:
            score += 3
        if idx >= total - 2:
            score += 3
        if PRIORITY_HEADERS.search(p.text):
            score += 4
        scored.append((score, idx, p))

    # Pick highest-scoring pages within budget, then restore original page order
    scored.sort(key=lambda x: (-x[0], x[1]))
    chosen_indices = set()
    budget = 0
    for _, idx, p in scored:
        block = f"[Page {p.page_num}]\n{p.text}\n\n"
        if budget + len(block) <= max_chars or not chosen_indices:
            chosen_indices.add(idx)
            budget += len(block)

    ordered = [f"[Page {pages[i].page_num}]\n{pages[i].text}" for i in sorted(chosen_indices)]
    return "\n\n".join(ordered)[:max_chars]


def parse_pdf_bytes(file_name: str, data: bytes) -> ParsedDocument:
    """Parse a PDF file from bytes, skipping scanned/unreadable PDFs gracefully."""
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            try:
                reader.decrypt("")
            except Exception:
                return ParsedDocument(
                    file_name=file_name,
                    status="skipped_error", parse_method="skipped",
                    warning="PDF 已加密且无法解密，已自动跳过",
                )

        pages: List[PageChunk] = []
        total_chars = 0
        for idx, page in enumerate(reader.pages, start=1):
            try:
                raw = page.extract_text() or ""
            except Exception:
                raw = ""
            cleaned = _clean_text(raw)
            if cleaned:
                pages.append(PageChunk(page_num=idx, text=cleaned))
                total_chars += len(cleaned)

        # Heuristic: scanned PDFs have almost no selectable text
        if total_chars < 80:
            return ParsedDocument(
                file_name=file_name,
                total_pages=len(reader.pages),
                status="skipped_scanned", parse_method="skipped",
                warning="可提取文本不足 80 字符",
            )

        extracted = _select_priority_text(pages, MAX_CHARS_PER_DOC)
        return ParsedDocument(
            file_name=file_name,
            total_pages=len(reader.pages),
            status="ok",
            pages=pages,
            extracted_text=extracted,
        )
    except Exception as exc:
        return ParsedDocument(
            file_name=file_name,
            status="skipped_error", parse_method="skipped",
            warning=f"PDF 解析失败（{type(exc).__name__}），已自动跳过",
        )


def sample_ocr_pages(page_count: int, max_pages: int = MAX_OCR_PAGES) -> list[int]:
    budget = min(page_count, max(0, max_pages))
    head = (budget + 1) // 2
    tail = budget - head
    return [*range(1, head + 1), *range(page_count - tail + 1, page_count + 1)]


def render_scanned_pages_to_b64(data: bytes, max_pages: int = MAX_OCR_PAGES) -> list[tuple[int, str]]:
    """Render the sampled physical pages. A single damaged page must not lose its neighbours."""
    import pymupdf

    images = []
    with pymupdf.open(stream=data, filetype="pdf") as pdf:
        if pdf.needs_pass and not pdf.authenticate(""):
            return images
        for n in sample_ocr_pages(len(pdf), max_pages):
            try:
                page = pdf[n - 1]
                if page.rect.get_area() * (OCR_DPI / 72) ** 2 > _MAX_RENDER_PIXELS:
                    continue
                pix = page.get_pixmap(dpi=OCR_DPI, colorspace=pymupdf.csRGB, alpha=False, annots=False)
                jpeg = pix.tobytes("jpeg", jpg_quality=OCR_JPEG_QUALITY)
                images.append((n, base64.b64encode(jpeg).decode("ascii")))
            except (RuntimeError, ValueError, MemoryError):
                continue
    return images


def apply_ocr_pages(doc: ParsedDocument, pages: list[PageChunk]) -> None:
    doc.pages = sorted(pages, key=lambda p: p.page_num)
    doc.extracted_text = _select_priority_text(doc.pages)
    doc.status = "ok"
    doc.parse_method = "ocr"
    doc.warning = None
