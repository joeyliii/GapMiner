"""Analysis entry points run locally in a dedicated WebAssembly worker."""
import json
from contextlib import ExitStack, aclosing

from js import gapMinerEvent, gapMinerFinished, gapMinerSource
from pyodide.ffi import to_js
from backend.uploads import expand_uploaded_files, read_source_pdf


def progress(event, payload):
    gapMinerEvent(event, json.dumps(payload, ensure_ascii=False))


def finish(result, context):
    gapMinerFinished(json.dumps({"result": result, "context": context}, ensure_ascii=False))


async def execute(raw_options):
    o = json.loads(raw_options)
    if o["kind"] == "source":
        with open("/inputs/0", "rb") as stream:
            pdf = read_source_pdf(stream, o["names"][0], o["indices"])
        gapMinerSource(to_js(memoryview(pdf)))
        return

    from backend.llm_client import chat_json
    from backend.pipeline import run_analysis_pipeline
    from backend.review_core import load_context, retry_topics, snapshot_context
    from backend.schemas import AnalysisResult

    creds = (o["key"], o["url"], o["model"])
    if o["kind"] == "recheck":
        result = AnalysisResult.model_validate(o["record"])
        session = load_context(result, o["context"])

        async def complete(system, prompt):
            return await chat_json(*creds, system, prompt)

        result = await retry_topics(session, complete, o.get("topic_id"))
        finish(result.model_dump(), o["context"] if result.audit_token else None)
        return

    with ExitStack() as stack:
        files = [(name, stack.enter_context(open(f"/inputs/{i}", "rb"))) for i, name in enumerate(o["names"])]
        expanded = expand_uploaded_files(files)
    if o["kind"] == "restore":
        from backend.restore_core import parse_old_report, review_restored_report
        old = parse_old_report(o["report"].encode("utf-8"))

        async def emit(payload):
            progress("progress", payload)

        restored = await review_restored_report(expanded, old, *creds, o["vision"], o["ocr"], emit)
        finish(restored.model_dump(), snapshot_context(restored))
        return

    locations = [(item.upload_index, item.member_indices) for item in expanded]
    sources = [(item.name, item.data) for item in expanded]
    del expanded
    context = None

    async def checkpoint(result):
        nonlocal context
        context = snapshot_context(result)
        return result

    async with aclosing(run_analysis_pipeline(sources, o["idea"], *creds, o["ocr"], o["vision"],
                                              locations, on_result=checkpoint)) as events:
        async for block in events:
            header, _, data = block.strip().partition("\ndata: ")
            event = header.removeprefix("event: ")
            if event == "result":
                finish(json.loads(data), context)
            else:
                progress(event, json.loads(data))
