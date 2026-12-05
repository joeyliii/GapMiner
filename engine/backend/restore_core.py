"""Rebuild and review a Markdown report from the supplied physical PDF pages."""
import json
import re
from contextlib import aclosing
from dataclasses import asdict, dataclass

from .audit import pending
from .batch import REDUCE_LIMIT, prompt_card, select_evidence
from .grounding import copy_source_quote, ground_evidence_card
from .llm_client import chat_json
from .pdf_parser import parse_pdf_bytes, sample_ocr_pages
from .pipeline import _document_names
from .review_core import recheck_result
from .restore_coverage import apply_restore_coverage
from .retrieval import retrieve_passages
from .scan_reader import ScanReader
from .schemas import (AnalysisResult, CitationIssue, DocumentSource, EvidenceCard, GapItem, OcrIssue, OcrReport,
                      Reduction, TopicSuggestion)
from .runtime import run_cpu

TOPIC_HEADER = re.compile(r"^### \d+\. \[([^\]\n]+)\] (.+)$", re.M)
CARD_HEADER = re.compile(r"^- \*\*\[(E\d+)\] (.+?\.pdf) \(Page (\d+), (.+?)\)\*\*$", re.M | re.I)


def _entries(body, heading):
    matches = list(heading.finditer(body))
    for i, match in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
        yield match.groups(), body[match.end():end].strip("\n")


def parse_old_report(raw: bytes):
    try:
        text = raw.decode("utf-8-sig").replace("\r\n", "\n")
    except UnicodeDecodeError as exc:
        raise ValueError("请选择 GapMiner 导出的 UTF-8 Markdown 报告。") from exc
    main, sep, appendix = text.partition("\n## 原文证据卡片附录\n")
    if not sep or not re.search(r"^- \*\*运行模式\*\*：live$", main, re.M):
        raise ValueError("请选择从真实分析结果页导出的完整 GapMiner 报告。")
    section = re.search(r"^## 待核查选题（(\d+)）\s*\n(.*?)^## 已降级选题（\d+）", main, re.M | re.S)
    total = re.search(r"^- \*\*有效文献数\*\*：(\d+) 篇$", main, re.M)
    if not section or not total or not int(section[1]):
        raise ValueError("报告缺少待核查选题或有效文献数。")
    gaps, topics = [], []
    for (tid, title), block in _entries(section[2], TOPIC_HEADER):
        fields = dict(re.findall(r"^- \*\*([^*]+)\*\*：(.*(?:\n(?!- \*\*|\s*$)[^\n]+)*)", block, re.M))
        gid = f"G{len(gaps) + 1}"
        refs = list(dict.fromkeys(re.findall(r"\[(E\d+)\]", fields.get("支撑证据编号", ""))))
        gap = GapItem(gap_id=gid, title=fields.get("研究缺口标题", ""), description=fields.get("具体缺口判断", ""),
                      gap_type="other", gap_type_label=fields.get("缺口类型", "研究缺口"), supporting_card_ids=refs,
                      confidence_level="unverified")
        _, check = pending(gid, fields.get("审核依据", "等待重新核查。"))
        if "模型待核引句" in fields:
            labels = {"模型待核引句": "claimed_quote", "模型段落编号": "passage_id", "模型标注文件": "file_name",
                      "模型标注页码": "page_num", "送审文件": "located_file", "送审页码": "located_page"}
            try:
                values = {name: json.loads(fields[label]) for label, name in labels.items() if label in fields}
                check.citation_issue = CitationIssue(reason=check.detail, **values)
            except (ValueError, TypeError) as exc:
                raise ValueError(f"选题 {tid} 的待核引句记录不完整，请使用原始导出报告。") from exc
        topics.append(TopicSuggestion(topic_id=tid, title_zh=title, title_en=fields.get("英文参考题目", ""),
                                      gap_id=gid, gap_type_label=gap.gap_type_label, confidence="unverified",
                                      confidence_label="待核查", idea_alignment=fields.get("想法契合点", ""),
                                      research_approach=fields.get("初步研究思路", ""), card_ids=refs, counter_check=check))
        gaps.append(gap)
    if len({t.topic_id for t in topics}) != len(topics) or len(topics) != int(section[1]):
        raise ValueError("报告的待核查选题编号重复或记录不完整。")
    cards = []
    for (cid, name, page, section_name), block in _entries(appendix, CARD_HEADER):
        source = re.search(rf"^{re.escape(name)} · 第 {page} 页(?: · [^\n]*)?\n\n((?:    [^\n]*(?:\n|$))+)", block, re.M)
        summary = re.search(r"^  - 摘要：(.*)$", block, re.M)
        if not source or not summary:
            raise ValueError(f"证据卡 {cid} 缺少出处或原句，请重新导出完整报告。")
        quote = "\n".join(line[4:] for line in source[1].splitlines())
        cards.append(EvidenceCard(card_id=cid, file_name=name, page_num=int(page), section=section_name,
                                  evidence_type="finding", summary_zh=summary[1], verbatim_quote=quote, verified=False))
    ids = {c.card_id for c in cards}
    if not cards or len(ids) != len(cards) or any(not ids.issuperset(t.card_ids) for t in topics):
        raise ValueError("报告的证据卡附录不完整或编号重复。")
    idea = re.search(r"^- \*\*初步研究想法\*\*：(.*)$", main, re.M)
    idea = idea[1] if idea and idea[1] != "（纯文献盲挖）" else ""
    skipped = {m[1] for m in re.finditer(r"^- \*\*跳过文献\*\*：(.+?\.pdf)（", main, re.M | re.I)}
    recognized = {}
    ocr_section = re.search(r"^## 扫描件 OCR 识别记录\n(.*?)^---$", main, re.S | re.M)
    if ocr_section:
        for (name,), block in _entries(ocr_section[1], re.compile(r"^### (.+)$", re.M)):
            pages = re.search(r"^- 识别成功：第 ([\d、]+) 页。$", block, re.M)
            if pages:
                recognized[name] = {int(n) for n in pages[1].split("、")}
    return int(total[1]), skipped, idea, topics, gaps, cards, recognized


@dataclass
class RestoreProgress:
    documents_total: int
    cards_total: int
    topics_total: int
    ocr_total: int
    review_model: str
    ocr_model: str
    documents_done: int = 0
    documents_skipped: int = 0
    cards_done: int = 0
    cards_verified: int = 0
    cards_excluded: int = 0
    ocr_done: int = 0
    ocr_skipped: int = 0
    ocr_requested: int = 0

    async def send(self, emit, stage, message, file_name=None, page_num=None):
        if emit is not None:
            await emit({**asdict(self), "stage": stage, "message": message,
                        "file_name": file_name, "page_num": page_num})


def _verify_restored_card(card, documents, recognized):
    doc = documents.get(card.file_name)
    if doc is None:
        card.verified = False
        return
    if card.file_name in recognized or doc.parse_method == "ocr":
        # A repeated sentence on another sampled page cannot restore the original OCR citation.
        page = next((p for p in doc.pages if p.page_num == card.page_num), None)
        original = copy_source_quote(page.text, card.verbatim_quote) if page else None
        card.verified = original is not None
        if original is not None:
            card.verbatim_quote = original
            card.verify_note = "已核对原物理页中的引句。"
        return
    if not ground_evidence_card(card, documents).verified:
        raise ValueError(f"证据卡 {card.card_id} 的引句无法在 {card.file_name} 中复现。请核对原件。")


async def restore_evidence(expanded, report, api_key, base_url, model, vision_model, enable_ocr, progress, emit):
    valid_count, skipped, idea, topics, gaps, cards, recognized = report
    names = _document_names([(item.name, item.data) for item in expanded])
    if (len(set(names) - skipped) != valid_count or not skipped.issubset(names)
            or not ({c.file_name for c in cards} | set(recognized)).issubset(names)):
        raise ValueError("所选文献的数量或文件名与旧报告不符，请选择原来整批 PDF 或 ZIP。")
    docs, ocr = [], []
    skipped_files = [{"file_name": name, "warning": "原报告已跳过"} for name in sorted(skipped)]
    reader = ScanReader(api_key, base_url, vision_model.strip() or model)
    sources = [DocumentSource(file_name=name, upload_index=item.upload_index, member_indices=item.member_indices)
               for name, item in zip(names, expanded)]
    for index, name in enumerate(names):
        item = expanded[index]
        expanded[index] = None  # Release each PDF's bytes after its parsing/OCR completes.
        if name in skipped:
            continue
        await progress.send(emit, "documents", f"正在读取 {name} 的文本层。", name)
        doc = await run_cpu(parse_pdf_bytes, name, item.data)
        required_pages = recognized.get(name, set())
        if doc.status == "skipped_scanned":
            record = OcrReport(file_name=name, total_pages=doc.total_pages,
                               sampled_pages=sample_ocr_pages(doc.total_pages))
            ocr.append(record)
            if enable_ocr:
                async def page_event(n, status, message):
                    if status == "requested":
                        progress.ocr_requested += 1
                    elif status == "recognized" and n in required_pages:
                        progress.ocr_done += 1
                    await progress.send(emit, "ocr", f"{name} · 第 {n} 页：{message}", name, n)

                await progress.send(emit, "ocr", f"正在为 {name} 准备采样页。", name)
                async with aclosing(reader.read(doc, item.data, record, on_page=page_event)) as pages:
                    async for _ in pages:
                        pass
            else:
                doc.warning = "已关闭 OCR，本次跳过此扫描件。"
                record.issues.append(OcrIssue(code="OCR_DISABLED", page_nums=record.sampled_pages,
                                              message=doc.warning))
        del item
        available = {p.page_num for p in doc.pages} if doc.status == "ok" else set()
        if doc.parse_method == "text":
            progress.ocr_done += len(required_pages & available)
        progress.ocr_skipped += len(required_pages - available)
        progress.documents_done += 1
        if doc.status == "ok":
            docs.append(doc)
            message = f"已恢复 {name}。"
            if required_pages - available:
                message += f"旧报告中有 {len(required_pages - available)} 页本次无法恢复。"
        else:
            progress.documents_skipped += 1
            skipped_files.append({"file_name": name, "status": doc.status, "warning": doc.warning})
            message = f"已跳过 {name}。{doc.warning or '无法读取原文。'}"
        await progress.send(emit, "documents", message, name)
    expanded.clear()
    by_name = {doc.file_name: doc for doc in docs}
    await progress.send(emit, "evidence", "开始按原页核对报告中的引句。")
    for card in cards:
        await run_cpu(_verify_restored_card, card, by_name, recognized)
        progress.cards_done += 1
        if card.verified:
            progress.cards_verified += 1
            message = f"{card.card_id} 已回到原页。"
        else:
            progress.cards_excluded += 1
            message = f"{card.card_id} 无法回到原页，已排除。"
        await progress.send(emit, "evidence", message, card.file_name, card.page_num)
    coverage = apply_restore_coverage(valid_count, recognized, docs, cards, gaps, topics)
    cards = [c for c in cards if c.verified]
    required = {cid for t in topics for cid in t.card_ids}
    if len(required) > REDUCE_LIMIT:
        raise ValueError("待核查选题的支撑引文超出了单轮核查容量。")
    selected = [c for c in cards if c.card_id in required]
    remaining = REDUCE_LIMIT - len(selected)
    if remaining:
        selected.extend(select_evidence([c for c in cards if c.card_id not in required], idea, limit=remaining))
    result = AnalysisResult(mode="live", idea=idea, total_files=len(names), valid_files=len(docs), topics=topics,
        gaps=gaps, evidence_cards=cards, ocr_reports=ocr, document_names=names, restore_coverage=coverage,
        skipped_files=skipped_files, document_sources=sources,
        file_parse_methods={name:by_name[name].parse_method if name in by_name else "skipped" for name in names},
        reduction=Reduction(total_cards=len(cards), selected_card_ids=[c.card_id for c in selected], limit=REDUCE_LIMIT))
    passages = []
    if docs and selected:
        await progress.send(emit, "retrieval", "正在本次可读原文中检索反证片段。")
        passages = await run_cpu(retrieve_passages, [g.model_dump() for g in gaps],
                                           [t.model_dump() for t in topics], docs, cards=[prompt_card(c) for c in selected])
    return result, docs, selected, passages


async def review_restored_report(expanded, old, api_key, base_url, model, vision_model, enable_ocr, emit,
                                 request_json=chat_json):
    valid_count, _, _, topics, _, cards, recognized = old
    progress = RestoreProgress(valid_count, len(cards), len(topics), sum(map(len, recognized.values())),
                               model, vision_model.strip() or model)
    result, docs, selected, passages = await restore_evidence(expanded, old, api_key, base_url, model,
                                                            vision_model, enable_ocr, progress, emit)

    async def complete(system, prompt):
        await progress.send(emit, "audit", f"原文片段检索完成，正在等待 {model} 返回复核结果。")
        return await request_json(api_key, base_url, model, system, prompt)

    reviewed = await recheck_result(result, selected, passages, docs, complete)
    await progress.send(emit, "done", "本次恢复处理结束，正在打开结果。")
    return reviewed
