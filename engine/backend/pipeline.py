from .runtime import run_cpu
import json
from collections import defaultdict
from contextlib import aclosing
from pathlib import PurePath
from typing import AsyncGenerator, Dict, List, Tuple
from .audit import AuditEvidence, audit_records, candidate_record, pending
from .batch import RECOMMENDED_BATCH, REDUCE_LIMIT, map_papers, prompt_card, select_evidence
from .retrieval import retrieve_passages
from .llm_client import LLMClientError, chat_json
from .review_core import (CONFIDENCE_LABELS, REVIEW_SYSTEM, pending_targets, recheck_result, review_prompt,
                      save_for_recheck)
from .scan_reader import ScanReader
from .schemas import AnalysisResult, DocumentSource, GapItem, Reduction, TopicSuggestion

def _sse(event: str, payload: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _document_names(files):
    original = {name for name, _ in files}
    used = set()
    names = []
    for name, _ in files:
        candidate = name
        if candidate in used:
            path = PurePath(name)
            number = 2
            while True:
                candidate = f"{path.stem} ({number}){path.suffix}"
                if candidate not in original and candidate not in used:
                    break
                number += 1
        used.add(candidate)
        names.append(candidate)
    return names


def _valid_refs(ids, valid):
    if not isinstance(ids, list) or any(not isinstance(cid, str) or cid not in valid for cid in ids):
        return []
    return list(dict.fromkeys(ids))


def _candidate_rows(rows, id_field):
    if not isinstance(rows, list):
        return False
    ids = [row.get(id_field) for row in rows if isinstance(row, dict)]
    return (len(ids) == len(rows) and all(isinstance(i, str) and i.strip() for i in ids)
            and len(set(ids)) == len(ids))


async def run_analysis_pipeline(
    files: List[Tuple[str, bytes]],
    idea: str,
    api_key: str,
    base_url: str,
    model: str,
    enable_ocr: bool = True,
    vision_model: str = "",
    upload_locations: list[tuple[int, list[int]]] | None = None,
    on_result=None,
) -> AsyncGenerator[str, None]:
    """
    4-Stage Streaming Research-Gap Mining Pipeline:
      Stage 1: Parse native text, optionally transcribe sampled pages of scanned PDFs
      Stage 2: Extract verbatim EvidenceCards + Order-Preserving Hard Grounding
      Stage 3: Cross-document Gap Mining & Topic Generation (anchored to user idea)
      Stage 4: Red-Team Counter-Evidence Audit (cards + raw PDF page retrieval + strict consistency check)
    """
    try:
        total = len(files)
        names = _document_names(files)
        locations = upload_locations if upload_locations is not None else [(i, []) for i in range(total)]
        sources = [DocumentSource(file_name=name, upload_index=i, member_indices=indices)
                   for name, (i, indices) in zip(names, locations)]
        yield _sse("progress", {"stage": 1, "percent": 8, "step": 2,
                               "message": f"本批共 {total} 篇 PDF，同时处理至多 4 篇。"})
        if total > RECOMMENDED_BATCH:
            yield _sse("log", {"level":"warn", "message": f"超过建议批量 {RECOMMENDED_BATCH} 篇，将继续处理全部 {total} 篇文献。"})
        scan_reader = ScanReader(api_key, base_url, vision_model.strip() or model)
        async def complete(system, prompt):
            return await chat_json(api_key, base_url, model, system, prompt)

        papers = []
        kept = 0
        async with aclosing(map_papers(files, names, idea, enable_ocr, scan_reader, complete)) as stream:
            async for kind, value in stream:
                if kind == "log":
                    yield _sse("log", value)
                    continue
                papers.append(value)
                kept += len(value.cards)
                count = len(papers)
                yield _sse("progress", {"stage": 2, "percent": 14 + (46 * count // total), "step": 2,
                                        "completed_files":count, "total_files":total, "verified_cards":kept,
                                        "message": f"已完成 {count}/{total} 篇，累计核验 {kept} 张证据卡。"})

        # Number evidence in stable upload order, independently of provider completion order.
        papers.sort(key=lambda paper: paper.index)
        parsed_docs = [p.doc for p in papers if p.doc.status == "ok"]
        skipped_files = [{"file_name":p.doc.file_name, "status":p.doc.status, "warning":p.doc.warning}
                         for p in papers if p.doc.status != "ok"]
        ocr_reports = [p.report for p in papers if p.report]
        file_parse_methods = {p.doc.file_name:p.doc.parse_method for p in papers}
        if not parsed_docs:
            reason = scan_reader.unavailable.message if scan_reader.unavailable else next(
                (f["warning"] for f in skipped_files if f["status"] == "skipped_scanned"), "请检查文件格式及密码。")
            yield _sse("error", {"code":"NO_VALID_PDF", "message":"本批没有可用于分析的文献。" + reason,
                                 "skipped_files":skipped_files, "ocr_reports":[r.model_dump() for r in ocr_reports]})
            return

        all_cards = [card for p in papers for card in p.cards]
        if not all_cards:
            error = next((p.error for p in papers if p.error), None)
            yield _sse("error", {"code":error.code if error else "NO_VERIFIED_EVIDENCE",
                                 "message":error.message if error else "未能从文献中核验出能定位到原页的证据卡，请检查 PDF 质量或更换模型。"})
            return
        for i, card in enumerate(all_cards, start=1):
            card.card_id = f"E{i}"
        selected_cards = select_evidence(all_cards, idea)
        reduction = Reduction(total_cards=len(all_cards), selected_card_ids=[c.card_id for c in selected_cards], limit=REDUCE_LIMIT)
        yield _sse("progress", {"stage":3, "percent":68, "step":3,
                               "message":f"已核验 {len(all_cards)} 张证据卡，选取 {len(selected_cards)} 张进行缺口聚类与反证审核。"})
        cards_brief = [prompt_card(c) for c in selected_cards]

        sys_gaps = (
            "You are a senior academic advisor. Propose up to four concrete research gaps and corresponding topics supported by this batch. Return empty lists if evidence is insufficient. Work "
            "ONLY from the provided verified evidence cards. Anchor them to the user's research idea if provided. "
            "Write the user-facing fields in Simplified Chinese, except title_en.\n"
            'Return STRICT JSON: {"gaps": [{"gap_id": "G1", "title": str, '
            '"gap_type": "method"|"data"|"scenario"|"theory"|"other", "gap_type_label": str, '
            '"description": str, "supporting_card_ids": ["E1"]}], '
            '"topics": [{"topic_id": "T1", "gap_id": "G1", "title_zh": str, "title_en": str, '
            '"idea_alignment": str, "research_approach": str, "card_ids": ["E1"]}]}'
        )
        user_gaps = (
            f"User Research Idea: {idea or 'None (pure literature-driven mining)'}\n\n"
            f"Verified Evidence Cards:\n{json.dumps(cards_brief, ensure_ascii=False)}"
        )
        gap_resp = await chat_json(api_key, base_url, model, sys_gaps, user_gaps)
        if (not isinstance(gap_resp, dict) or not _candidate_rows(gap_resp.get("gaps"), "gap_id")
                or not _candidate_rows(gap_resp.get("topics"), "topic_id")):
            yield _sse("error", {"code": "INVALID_MODEL_DATA", "message": "候选缺口或选题编号缺失、重复或格式不正确，请重试。"})
            return
        raw_gaps, raw_topics = gap_resp["gaps"], gap_resp["topics"]

        # ---------- STAGE 4: Red-Team Counter-Evidence Audit (with Raw PDF Retrieval) ----------
        yield _sse("progress", {"stage": 4, "percent": 82, "step": 4, "message": "正在检索原始 PDF 正文，并调用模型逐项审核反证…"})

        raw_passages = await run_cpu(retrieve_passages, raw_gaps, raw_topics, parsed_docs, cards=cards_brief)

        records = {}
        audit_error = None
        if raw_gaps:
            try:
                audit_response = await complete(REVIEW_SYSTEM, review_prompt(raw_gaps, raw_topics, cards_brief, raw_passages))
                records = audit_records(audit_response)
            except LLMClientError as exc:
                audit_error = exc
                yield _sse("log", {"level": "warn", "message": "首次反证审核未完成：" + exc.message})
        evidence = AuditEvidence(selected_cards, raw_passages, parsed_docs)
        valid_card_ids = evidence.card_ids
        gaps_by_id: Dict[str, GapItem] = {}
        final_gaps: List[GapItem] = []

        topics_by_gap = defaultdict(list)
        for topic in raw_topics:
            if isinstance(topic.get("gap_id"), str):
                topics_by_gap[topic["gap_id"]].append(topic["topic_id"])

        checks = {}
        for g in raw_gaps:
            gid = g["gap_id"]
            sup_ids = _valid_refs(g.get("supporting_card_ids"), valid_card_ids)
            has_description = all(isinstance(g.get(k), str) and g[k].strip() for k in ("title", "description"))
            topic_ids = topics_by_gap[gid]
            levels = set()
            for tid in topic_ids or [None]:
                if has_description:
                    record = candidate_record(records, gid, tid, len(topic_ids))
                    check = evidence.assess(gid, record, bool(sup_ids))
                    if audit_error and check[0] == "unverified":
                        check = pending(gid, "首次反证审核未完成：" + audit_error.message)
                else:
                    check = pending(gid, "模型未给出完整的缺口标题和判断依据。")
                checks[gid, tid] = check
                levels.add(check[0])

            g_item = GapItem(
                gap_id=gid,
                title=g["title"].strip() if isinstance(g.get("title"), str) else "",
                gap_type=g.get("gap_type", "other") if g.get("gap_type") in ("method", "data", "scenario", "theory", "other") else "other",
                gap_type_label=str(g.get("gap_type_label", "研究缺口")),
                description=g["description"].strip() if isinstance(g.get("description"), str) else "",
                supporting_card_ids=sup_ids,
                confidence_level=next(iter(levels)) if len(levels) == 1 else "unverified",
            )
            gaps_by_id[gid] = g_item
            final_gaps.append(g_item)

        final_topics: List[TopicSuggestion] = []
        for t in raw_topics:
            gid = t.get("gap_id") if isinstance(t.get("gap_id"), str) else ""
            title = t["title_zh"].strip() if isinstance(t.get("title_zh"), str) else ""
            g_item = gaps_by_id.get(gid)
            cids = _valid_refs(t.get("card_ids"), valid_card_ids)
            if not t.get("card_ids") and g_item:
                cids = list(g_item.supporting_card_ids)

            if not g_item:
                conf, cc = pending(gid, "选题缺少对应的研究缺口。")
            elif not title:
                conf, cc = pending(gid, "模型未给出可核查的选题标题。")
            elif not cids:
                conf, cc = evidence.assess(gid, None, False)
            else:
                conf, cc = checks[gid, t["topic_id"]]

            final_topics.append(
                TopicSuggestion(
                    topic_id=t["topic_id"],
                    title_zh=title or "未提供选题标题",
                    title_en=str(t.get("title_en", "Untitled Research Topic")),
                    gap_id=gid,
                    gap_type_label=g_item.gap_type_label if g_item else "研究缺口",
                    confidence=conf,
                    confidence_label="🔴 支撑引文无法回溯 · 已降级" if conf == "downgraded" and not cc.counter_found else CONFIDENCE_LABELS[conf],
                    idea_alignment=str(t.get("idea_alignment", "基于上传文献生成的候选方向。")),
                    research_approach=str(t.get("research_approach", "建议结合实证数据进一步验证。")),
                    card_ids=cids,
                    counter_check=cc,
                )
            )

        all_downgraded = len(final_topics) > 0 and all(t.confidence == "downgraded" for t in final_topics)

        result = AnalysisResult(
            mode="live",
            idea=idea,
            total_files=len(files),
            document_names=names,
            document_sources=sources,
            reduction=reduction,
            processing_warnings=[{"file_name":p.doc.file_name, "warning":p.error.message} for p in papers if p.error],
            valid_files=len(parsed_docs),
            skipped_files=skipped_files,
            file_parse_methods=file_parse_methods,
            ocr_reports=ocr_reports,
            evidence_cards=all_cards,
            gaps=final_gaps,
            topics=final_topics,
            all_downgraded=all_downgraded,
        )

        targets = pending_targets(result, evidence)
        if targets:
            if audit_error and audit_error.code in ("MISSING_API_KEY", "INVALID_API_KEY", "BAD_REQUEST", "RATE_LIMITED"):
                # Another immediate request would use the same rejected credentials or quota.
                save_for_recheck(result, selected_cards, raw_passages, parsed_docs)
            else:
                yield _sse("progress", {"stage": 4, "percent": 93, "step": 4,
                                        "message": f"正在对 {len(targets)} 个待核查选题自动补核一次，复用已读取的原文与引文。"})
                result = await recheck_result(result, selected_cards, raw_passages, parsed_docs, complete)
        if on_result is not None:
            result = await on_result(result)
        yield _sse("progress", {"stage": 4, "percent": 100, "step": 4, "message": "分析完成，请查看推荐、待核查与降级结果。"})
        yield _sse("result", result.model_dump())

    except LLMClientError as exc:
        yield _sse("error", {"code": exc.code, "message": exc.message})
    except Exception as exc:
        yield _sse("error", {"code": "INTERNAL_ERROR", "message": f"流水线执行异常：{type(exc).__name__}"})
