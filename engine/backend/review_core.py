"""Targeted audit retries reuse grounded source material from the current analysis."""
import asyncio
import json
import secrets
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from .audit import AuditEvidence, PassageCitation, audit_records, candidate_record
from .batch import prompt_card
from .llm_client import LLMClientError
from .runtime import ReviewError
from .schemas import AnalysisResult, EvidenceCard, ParsedDocument

CONFIDENCE_LABELS = {
    "high": "🟢 高置信度 · 已审材料中未见反证",
    "medium": "🟡 中置信度 · 已降级为细分场景",
    "downgraded": "🔴 已定位反证 · 已降级",
    "unverified": "⚪ 待核查",
}

REVIEW_SYSTEM = (
    "You are a strict Red-Team academic reviewer. For EVERY candidate gap/topic, search BOTH the provided "
    "evidence cards AND the retrieved raw PDF page excerpts for counter-evidence, partial prior solutions, "
    "or over-claiming.\n"
    "- If strong counter-evidence refutes the gap, set confidence_level='downgraded' and counter_found=true.\n"
    "- If partial prior work exists and scope must be narrowed, set confidence_level='medium' and counter_found=true.\n"
    "- If no counter-evidence exists and supporting cards are solid, set confidence_level='high' and counter_found=false.\n"
    "- Only list card IDs in `counter_card_ids` that actually provide counter-evidence (leave empty [] if none).\n"
    "Use passage_id from a retrieved excerpt and copy a contiguous verbatim_quote from it. "
    "For a high-confidence audit use counter_found=false, both counter lists empty, downgrade_reason=null and adjusted_scope=null. "
    "An audit with counter_found=true needs at least one grounded counter source. "
    "Supply evidence for EVERY counter claim. A narrowed scope must be explicit. "
    "Return one separate audit for each topic using BOTH its gap_id and topic_id, even when topics share "
    "a gap. Use topic_id=null for a gap with no associated topics. Give a nonempty summary and detail "
    "in Simplified Chinese for every audit and limit conclusions to the inspected material. "
    "If previous_review_issue is provided, independently recheck that candidate and address the "
    "identified issue using the supplied sources. For a failed counter-citation, correct it with a verbatim "
    "counter_passage. To retract it, provide citation_resolution={explanation,source:{passage_id,verbatim_quote}} "
    "explaining in Simplified Chinese exactly why the original page was misread, using text from that page. "
    "Never discard a counterexample just to pass validation.\n"
    'Return STRICT JSON: {"audits": [{"gap_id": str, "topic_id": str|null, "confidence_level": "high"|"medium"|"downgraded", '
    '"counter_found": bool, "counter_card_ids": [str], "counter_passages": [{"passage_id": "P1", "verbatim_quote": str}], "summary": str, "detail": str, '
    '"downgrade_reason": str|null, "adjusted_scope": str|null, '
    '"citation_resolution": {"explanation": str, "source": {"passage_id": str, "verbatim_quote": str}}|null}]}'
)


def review_prompt(raw_gaps, raw_topics, cards_brief, raw_passages):
    return (
        f"Candidate Gaps:\n{json.dumps(raw_gaps, ensure_ascii=False)}\n\n"
        f"Candidate Topics:\n{json.dumps(raw_topics, ensure_ascii=False)}\n\n"
        f"Selected Verified Evidence Cards:\n{json.dumps(cards_brief, ensure_ascii=False)}\n\n"
        f"Retrieved Raw PDF Page Excerpts (check for counter-examples missed in Stage 2):\n"
        f"{json.dumps(raw_passages, ensure_ascii=False)}"
    )


def pending_targets(result: AnalysisResult, evidence: AuditEvidence):
    """An audit can repair a review, but cannot invent a missing topic, gap or source."""
    gaps = {g.gap_id: g for g in result.gaps}
    targets = []
    if result.mode != "live" or not evidence.passages:
        return targets
    for topic in result.topics:
        gap = gaps.get(topic.gap_id)
        if topic.confidence != "unverified" or not gap:
            continue
        if not gap.title.strip() or not gap.description.strip() or topic.title_zh.strip() in ("", "未提供选题标题"):
            continue
        if (gap.supporting_card_ids and topic.card_ids
                and evidence.card_ids.issuperset(gap.supporting_card_ids)
                and evidence.card_ids.issuperset(topic.card_ids)):
            targets.append(topic)
    return targets


@dataclass
class AuditSession:
    result: AnalysisResult
    cards: list[dict]
    evidence: AuditEvidence
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    expiry: asyncio.TimerHandle | None = None


# No PDF file, API key or model configuration is retained. Each entry only needs the
# card prompts, retrieved windows and their source pages to check the page boundaries.
_SESSIONS: OrderedDict[str, AuditSession] = OrderedDict()
SESSION_LIMIT = 8
SESSION_SECONDS = 2 * 60 * 60


class SavedPassage(BaseModel):
    passage_id: str = Field(min_length=1)
    file_name: str = Field(min_length=1)
    page_num: int = Field(ge=1)
    start: int | None = Field(default=None, ge=0)
    excerpt: str = Field(min_length=1)


class SavedContext(BaseModel):
    version: Literal[1]
    card_ids: list[str]
    passages: list[SavedPassage]
    documents: list[ParsedDocument]


def snapshot_context(result: AnalysisResult) -> dict | None:
    if not result.audit_token:
        return None
    session = _SESSIONS.get(result.audit_token)
    if session is None:
        raise ValueError("补核原页已过期。")
    docs = {}
    for window in session.evidence.passages:
        name, page = window["file_name"], window["page_num"]
        docs.setdefault(name, {})[page] = session.evidence.pages[name, page]
    documents = []
    for name, pages in docs.items():
        documents.append({"file_name": name, "pages": [{"page_num": n, "text": text} for n, text in pages.items()]})
    return {"version": 1, "card_ids": [card["card_id"] for card in session.cards],
            "passages": session.evidence.passages, "documents": documents}


def forget_context(token: str) -> None:
    session = _SESSIONS.pop(token, None)
    if session and session.expiry:
        session.expiry.cancel()


def load_context(result, raw) -> AuditSession:
    try:
        saved = SavedContext.model_validate(raw)
        cards = {c.card_id: c for c in result.evidence_cards if c.verified}
        passages = [p.model_dump(exclude_none=True) for p in saved.passages]
        session = _context(result, [cards[i] for i in saved.card_ids], passages, saved.documents)
        if (not passages or not saved.card_ids or session.evidence.passages != passages
                or len({p.passage_id for p in saved.passages}) != len(passages)
                or set(result.audit_retryable_topic_ids) != {t.topic_id for t in pending_targets(result, session.evidence)}):
            raise ValueError("Invalid audit checkpoint")
        return session
    except (ValueError, KeyError) as exc:
        raise ReviewError(409, "这条历史记录的核查原页不完整。可导出报告，配合原始文献恢复。") from exc


def _remember(session: AuditSession):
    token = secrets.token_urlsafe(32)
    while len(_SESSIONS) >= SESSION_LIMIT:
        _, old = _SESSIONS.popitem(last=False)
        old.expiry.cancel()
    _SESSIONS[token] = session
    session.result.audit_token = token
    session.result.audit_retryable_topic_ids = [t.topic_id for t in pending_targets(session.result, session.evidence)]
    session.expiry = asyncio.get_running_loop().call_later(SESSION_SECONDS, _SESSIONS.pop, token, None)


def _context(result: AnalysisResult, selected_cards: list[EvidenceCard], raw_passages: list[dict],
             parsed_docs: list[ParsedDocument]) -> AuditSession:
    return AuditSession(result, [prompt_card(c) for c in selected_cards],
                        AuditEvidence(selected_cards, raw_passages, parsed_docs))


def save_for_recheck(result, selected_cards, raw_passages, parsed_docs):
    session = _context(result, selected_cards, raw_passages, parsed_docs)
    if pending_targets(result, session.evidence):
        _remember(session)


def _citation_review(previous, record, confidence, review, evidence):
    issue = previous.citation_issue
    if not issue and "原句或页码无法核实" not in previous.detail:
        return confidence, review
    if confidence != "unverified" and review.counter_found and review.counter_sources:
        return confidence, review
    if confidence == "high" and issue and issue.located_file and issue.located_page:
        correction = record.get("citation_resolution")
        if isinstance(correction, dict) and isinstance(correction.get("explanation"), str):
            note = correction["explanation"].strip()
            try:
                citation = PassageCitation.model_validate(correction.get("source"))
            except ValidationError:
                citation = None
            source = evidence.source_for(citation) if citation and note else None
            if source and (source.file_name, source.page_num) == (issue.located_file, issue.located_page):
                review.correction_note, review.correction_source = note, source
                return confidence, review
    # Keep the original failed claim and its page when a later response silently omits it.
    return "unverified", previous


async def retry_topics(session, complete, topic_id=None):
    # Do not mutate published results until the entire review is available.
    result = session.result.model_copy(deep=True)
    targets = pending_targets(result, session.evidence)
    if not targets:
        result.audit_retryable_topic_ids = []
        result.audit_token = None
        return result
    if topic_id is not None:
        targets = [t for t in targets if t.topic_id == topic_id]
        if not targets:
            if all(t.topic_id != topic_id for t in result.topics):
                raise ReviewError(404, "该分析中没有这个选题。")
            return result

    gap_ids = {t.gap_id for t in targets}
    gaps = [g.model_dump(exclude={"confidence_level"}) for g in result.gaps if g.gap_id in gap_ids]
    topics = []
    for t in targets:
        row = t.model_dump(include={"topic_id", "gap_id", "title_zh", "title_en", "card_ids", "research_approach"})
        row["previous_review_issue"] = t.counter_check.detail
        if t.counter_check.citation_issue:
            row["citation_issue"] = t.counter_check.citation_issue.model_dump(exclude_none=True)
        topics.append(row)
    prompt = review_prompt(gaps, topics, session.cards, session.evidence.passages)
    scope = result.restore_coverage
    if scope and (scope.missing_pages or scope.excluded_card_ids or result.valid_files < scope.original_valid_files):
        prompt = (
            f"Restored material covers {result.valid_files} of {scope.original_valid_files} original papers "
            f"and {len(result.evidence_cards)} of {scope.original_cards} original cards. "
            "Some material is unavailable. Base each review on the surviving sources only, and explicitly "
            "limit the conclusion to the inspected material. Missing material cannot establish novelty.\n\n"
        ) + prompt
    response = await complete(REVIEW_SYSTEM, prompt)
    records = audit_records(response)
    # Legacy rows without topic_id remain ambiguous if a parent gap has other topics.
    topic_counts = Counter(t.gap_id for t in result.topics)
    for topic in targets:
        rec = candidate_record(records, topic.gap_id, topic.topic_id, topic_counts[topic.gap_id])
        confidence, review = session.evidence.assess(topic.gap_id, rec, has_support=True)
        confidence, review = _citation_review(topic.counter_check, rec, confidence, review, session.evidence)
        topic.confidence, topic.counter_check = confidence, review
        topic.confidence_label = CONFIDENCE_LABELS[confidence]
    for gap in result.gaps:
        if gap.gap_id in gap_ids:
            levels = {t.confidence for t in result.topics if t.gap_id == gap.gap_id}
            gap.confidence_level = levels.pop() if len(levels) == 1 else "unverified"
    result.audit_rechecks += 1
    result.all_downgraded = bool(result.topics) and all(t.confidence == "downgraded" for t in result.topics)
    result.audit_retryable_topic_ids = [t.topic_id for t in pending_targets(result, session.evidence)]
    if not result.audit_retryable_topic_ids:
        result.audit_token = None
    return result


async def recheck_result(result, selected_cards, raw_passages, parsed_docs, complete) -> AnalysisResult:
    """One automatic or restored review, retaining unresolved results for manual continuation."""
    session = _context(result, selected_cards, raw_passages, parsed_docs)
    targets = pending_targets(result, session.evidence)
    if not targets:
        return result
    try:
        session.result = await retry_topics(session, complete)
    except LLMClientError as exc:
        for topic in targets:
            topic.counter_check.detail += f" 本次补核未完成：{exc.message}"
        result.audit_rechecks += 1
    if pending_targets(session.result, session.evidence):
        _remember(session)
    return session.result
