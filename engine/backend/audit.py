"""Validate a model audit before it can affect a recommendation."""
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .grounding import copy_source_quote
from .schemas import CitationIssue, CounterCheck, EvidenceCard, ParsedDocument, SourceQuote


Text = Annotated[str, Field(min_length=1)]
_LEGACY_LOCATION = re.compile(
    r"^(?P<file>[^\n]+?\.pdf)\s*[,，·(（\[]?\s*(?:page\s*|p\.\s*|第\s*)"
    r"(?P<page>[0-9]+)\s*(?:页)?[)）\]]?\s*[:：·\n]\s*(?P<quote>.+)$", re.I | re.S)


class PassageCitation(BaseModel):
    model_config = ConfigDict(strict=True, str_strip_whitespace=True, extra="forbid")
    passage_id: Text | None = None
    file_name: Text | None = None
    page_num: Annotated[int, Field(gt=0)] | None = None
    verbatim_quote: Text


class ModelAudit(BaseModel):
    model_config = ConfigDict(strict=True, str_strip_whitespace=True)
    gap_id: Text
    topic_id: Text | None = None
    confidence_level: Literal["high", "medium", "downgraded"]
    counter_found: bool
    counter_card_ids: list[Text]
    counter_passages: list[PassageCitation | Text]
    summary: Text
    detail: Text
    downgrade_reason: str | None = None
    adjusted_scope: str | None = None


def pending(gap_id: str, reason: str) -> tuple[str, CounterCheck]:
    return "unverified", CounterCheck(gap_id=gap_id, audit_status="unverified",
                                      summary="待核查", detail=reason, counter_found=False)


class AuditEvidence:
    def __init__(self, cards: list[EvidenceCard], passages: list[dict], documents: list[ParsedDocument]):
        self.card_ids = {card.card_id for card in cards if card.verified}
        cited_pages = {(p["file_name"], p["page_num"]) for p in passages}
        self.pages = {(doc.file_name, page.page_num): page.text for doc in documents for page in doc.pages
                      if (doc.file_name, page.page_num) in cited_pages}
        self.passages = []
        for window in passages:
            page = self.pages.get((window["file_name"], window["page_num"]))
            excerpt = window["excerpt"]
            if not page or not excerpt:
                continue
            start = window.get("start")
            if ((start is None and excerpt in page)
                    or (isinstance(start, int) and start >= 0 and page.startswith(excerpt, start))):
                self.passages.append(window)

    def source_for(self, citation: PassageCitation | str) -> SourceQuote | None:
        return self.check_citation(citation)[0]

    def check_citation(self, citation: PassageCitation | str) -> tuple[SourceQuote | None, CitationIssue | None]:
        # Legacy reviews can supply a bare quote or a single location-prefixed string.
        if isinstance(citation, str):
            located = _LEGACY_LOCATION.fullmatch(citation)
            if located:
                quote, filename, page = located["quote"].strip(), located["file"], int(located["page"])
            else:
                quote, filename, page = citation, None, None
            pid = None
        else:
            quote, filename, page, pid = citation.verbatim_quote, citation.file_name, citation.page_num, citation.passage_id

        def unresolved(reason, window=None):
            return None, CitationIssue(
                claimed_quote=quote, reason=reason, passage_id=pid, file_name=filename, page_num=page,
                located_file=window["file_name"] if window else None,
                located_page=window["page_num"] if window else None,
                excerpt=window["excerpt"] if window else None)

        if not isinstance(citation, str) and not pid and not (filename and page):
            return unresolved("反证引句缺少段落编号或完整的文件名和物理页码。")
        windows = [w for w in self.passages if not pid or w["passage_id"] == pid]
        if pid and not windows:
            return unresolved("模型引用的段落编号不在本轮送审的原文片段中。")
        by_id = windows[0] if pid and len(windows) == 1 else None
        windows = [w for w in windows if (not filename or w["file_name"] == filename)
                   and (page is None or w["page_num"] == page)]
        if not windows:
            if by_id:
                return unresolved("模型标注的文件或页码与该段落实际所在页不一致。", by_id)
            return unresolved("本轮送审的原文片段中没有模型标注的文件和页码。")
        matches = {}
        for window in windows:
            key = (window["file_name"], window["page_num"])
            if key in matches:
                continue
            excerpt = copy_source_quote(window["excerpt"], quote)
            if excerpt is None:
                continue
            # Recheck against the complete page so the window edge cannot cut a number or word.
            original = copy_source_quote(self.pages.get(key, ""), excerpt)
            if original is not None:
                matches[key] = SourceQuote(file_name=key[0], page_num=key[1], verbatim_quote=original)
        if len(matches) == 1:
            return next(iter(matches.values())), None
        if matches:
            return unresolved("同一引句出现在多个原页，无法确定模型引用了哪一页。")
        # Only label a source as located when the model actually supplied a pointer to it.
        target = by_id or (windows[0] if filename and page and len(windows) == 1 else None)
        return unresolved("反证引句未通过逐字核对，无法在送审片段和对应原页定位完整的连续原句。", target)

    def assess(self, gid: str, record: dict | None, has_support: bool) -> tuple[str, CounterCheck]:
        if not has_support:
            return "downgraded", CounterCheck(
                gap_id=gid, audit_status="unverified", counter_found=False,
                summary="缺少已核验的支撑引文，已移出推荐。",
                detail="无法把这个候选缺口的支撑证据定位到本批文献。", downgrade_reason="支撑依据不足")
        if record is None:
            return pending(gid, "模型未返回能唯一对应本选题的审核记录，可能漏审、重复或编号不符。")
        try:
            audit = ModelAudit.model_validate(record)
        except ValidationError as exc:
            fields = list(dict.fromkeys(".".join(map(str, e["loc"])) for e in exc.errors()))
            return pending(gid, "审核记录字段缺失或格式不符：" + "、".join(fields[:3]) + "。")
        if audit.gap_id != gid:
            return pending(gid, "审核记录与候选缺口的编号不一致。")

        ids = list(dict.fromkeys(audit.counter_card_ids))
        if not self.card_ids.issuperset(ids):
            return pending(gid, "审核引用了无法核实的证据卡。")
        sources = []
        for citation in audit.counter_passages:
            source, issue = self.check_citation(citation)
            if issue is not None:
                level, check = pending(gid, issue.reason)
                check.citation_issue = issue
                return level, check
            if source not in sources:
                sources.append(source)

        conf = audit.confidence_level
        if audit.counter_found:
            if not (ids or sources):
                return pending(gid, "审核报告了反证，但没有可回溯的反证出处。")
            if conf == "high":
                conf = "medium" if audit.adjusted_scope and not audit.downgrade_reason else "downgraded"
            if conf == "medium" and not audit.adjusted_scope:
                return pending(gid, "审核建议收窄选题，但没有给出可核对的适用范围。")
        elif conf != "high" or ids or sources or audit.downgrade_reason or audit.adjusted_scope:
            return pending(gid, "审核结论、置信度与所列证据不一致，需要复查。")

        return conf, CounterCheck(
            gap_id=gid, audit_status="audited", counter_found=audit.counter_found,
            counter_card_ids=ids, counter_sources=sources,
            counter_passages=[f"{s.file_name} · Page {s.page_num}\n{s.verbatim_quote}" for s in sources],
            summary=audit.summary, detail=audit.detail,
            downgrade_reason=audit.downgrade_reason, adjusted_scope=audit.adjusted_scope)


def audit_records(response) -> dict[tuple[str, str | None], dict | None]:
    records = {}
    rows = response.get("audits") if isinstance(response, dict) else None
    for row in rows if isinstance(rows, list) else []:
        gid = row.get("gap_id") if isinstance(row, dict) else None
        if not isinstance(gid, str) or not gid.strip():
            continue
        tid = row.get("topic_id")
        if tid is not None and (not isinstance(tid, str) or not tid.strip()):
            continue
        key = (gid, tid)
        # Competing reviews for the same candidate must not overwrite one another.
        records[key] = row if key not in records else None
    return records


def candidate_record(records: dict, gid: str, tid: str | None, topic_count: int) -> dict | None:
    key = (gid, tid)
    if key in records:
        if tid is not None and topic_count == 1 and (gid, None) in records:
            return None
        return records[key]
    # Older providers may omit topic_id. Only one possible recipient is unambiguous.
    return records.get((gid, None)) if topic_count == 1 else None
