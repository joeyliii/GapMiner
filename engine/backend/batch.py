"""Bounded per-paper analysis and selection of evidence for the two synthesis calls."""
import asyncio
import math
from collections import Counter
from dataclasses import dataclass, field

from .runtime import run_cpu
from .grounding import ground_evidence_card
from .llm_client import LLMClientError
from .pdf_parser import parse_pdf_bytes, sample_ocr_pages
from .retrieval import _terms
from .schemas import EvidenceCard, OcrReport, ParsedDocument

MAP_CONCURRENCY = 4
RECOMMENDED_BATCH = 60
REDUCE_LIMIT = 50

EXTRACTION_PROMPT = (
    "You are a rigorous academic research analyst. Extract 2 to 4 high-value evidence items "
    "(limitations, unresolved conflicts, future work, or key empirical findings) from the paper.\n"
    "Write summary_zh in Simplified Chinese. CRITICAL RULE: verbatim_quote MUST be copied word-for-word "
    "without paraphrasing and page_num MUST match its physical [Page X] marker.\n"
    'Return STRICT JSON: {"cards":[{"page_num":int,"section":str,'
    '"evidence_type":"limitation"|"finding"|"conflict","verbatim_quote":str,"summary_zh":str}]}'
)


@dataclass
class Paper:
    index: int
    doc: ParsedDocument
    report: OcrReport | None = None
    cards: list[EvidenceCard] = field(default_factory=list)
    error: LLMClientError | None = None


def _ground_rows(doc, rows):
    cards = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            kind = row.get("evidence_type", "limitation")
            card = EvidenceCard(card_id="", file_name=doc.file_name, page_num=int(row.get("page_num", 1)),
                                section=str(row.get("section", "Body")), verbatim_quote=row.get("verbatim_quote", ""),
                                summary_zh=str(row.get("summary_zh", "")),
                                evidence_type=kind if kind in ("limitation", "finding", "conflict") else "limitation")
        except (ValueError, TypeError):
            continue
        card = ground_evidence_card(card, {doc.file_name: doc})
        if card.verified:
            if doc.parse_method == "ocr":
                card.verify_note = f"已匹配第 {card.page_num} 页 OCR 转写，请核对扫描原页"
            cards.append(card)
    return cards


async def map_papers(files, names, idea, enable_ocr, scan_reader, complete):
    slots = asyncio.Semaphore(MAP_CONCURRENCY)
    queue = asyncio.Queue()

    async def log(level, message):
        await queue.put(("log", {"level":level, "message":message}))

    async def process(index):
        try:
            async with slots:
                source = files[index][1]
                name = names[index]
                doc = await run_cpu(parse_pdf_bytes, name, source)
                paper = Paper(index, doc)
                if doc.status == "skipped_scanned":
                    sampled = sample_ocr_pages(doc.total_pages) if enable_ocr else []
                    paper.report = OcrReport(file_name=name,total_pages=doc.total_pages,sampled_pages=sampled)
                    async for level, message in scan_reader.read(doc, source, paper.report):
                        await log(level, message)
                if doc.status == "ok":
                    coverage = f"OCR 识别 {len(doc.pages)}/{doc.total_pages} 页" if doc.parse_method == "ocr" else f"共 {doc.total_pages} 页"
                    await log("info", f"已解析 {name}（{coverage}），正在逐篇取证。")
                    prompt = (f"File: {name}\nUser Research Idea (optional anchor): {idea or 'None (blind mining)'}"
                              f"\n\nPaper Excerpts:\n{doc.extracted_text}")
                    try:
                        raw = await complete(EXTRACTION_PROMPT, prompt)
                        rows = raw.get("cards") if isinstance(raw, dict) else None
                        if not isinstance(rows, list):
                            raise LLMClientError("INVALID_MODEL_DATA", "逐篇取证返回的证据列表格式不正确，请重试。")
                        paper.cards = await run_cpu(_ground_rows, doc, rows)
                        await log("info", f"{name}：通过 {len(paper.cards)} 条引文，拦截 {len(rows)-len(paper.cards)} 条。")
                    except LLMClientError as err:
                        if err.code in ("MISSING_API_KEY", "INVALID_API_KEY", "RATE_LIMITED", "BAD_REQUEST"):
                            raise
                        paper.error = err
                        await log("warn", f"{name} 取证失败：{err.message}")
                else:
                    await log("warn", f"跳过 {name}：{doc.warning}")
                await queue.put(("paper", paper))
        except Exception as err:
            await queue.put(("fatal", err))

    tasks = [asyncio.create_task(process(i)) for i in range(len(files))]
    try:
        remaining = len(tasks)
        while remaining:
            kind, payload = await queue.get()
            if kind == "fatal":
                raise payload
            if kind == "paper":
                remaining -= 1
            yield kind, payload
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def select_evidence(cards: list[EvidenceCard], idea: str, limit: int = REDUCE_LIMIT) -> list[EvidenceCard]:
    if len(cards) <= limit:
        return list(cards)
    query = _terms(idea)
    matches = [_terms(card.summary_zh + " " + card.verbatim_quote) & query for card in cards]
    frequency = Counter(t for hit in matches for t in hit)
    weights = {t: 1 + math.log((len(cards) + 1) / (n + 1)) for t, n in frequency.items()}
    within_paper = Counter()
    ranked = []
    for i, (card, matched) in enumerate(zip(cards, matches)):
        score = math.fsum(weights[t] for t in matched)
        score += 2 if card.evidence_type in ("limitation", "conflict") else 0
        ranked.append((-score, within_paper[card.file_name], i))
        within_paper[card.file_name] += 1
    chosen = sorted(i for _, _, i in sorted(ranked)[:limit])
    return [cards[i] for i in chosen]


def prompt_card(card: EvidenceCard) -> dict:
    row = {"card_id":card.card_id, "file_name":card.file_name, "page_num":card.page_num,
           "evidence_type":card.evidence_type, "summary_zh":card.summary_zh[:360],
           "verbatim_quote":card.verbatim_quote[:1200]}
    if len(card.verbatim_quote) > 1200:
        row["quote_is_excerpt"] = True
    return row
