"""Per-analysis visual transcription of sampled physical PDF pages."""
import asyncio
from concurrent.futures import ThreadPoolExecutor

from .llm_client import LLMClientError, VisionNotSupportedError, ocr_image_to_text
from .pdf_parser import _clean_text, apply_ocr_pages, render_scanned_pages_to_b64
from .runtime import IN_BROWSER, run_cpu
from .schemas import OcrIssue, OcrReport, PageChunk, ParsedDocument

# All MuPDF calls in the server run on one dedicated worker. Model HTTP calls are asynchronous.
_RENDERER = None if IN_BROWSER else ThreadPoolExecutor(max_workers=1, thread_name_prefix="pdf-render")


def _issue(report: OcrReport, nums: list[int], code: str, message: str) -> None:
    for issue in report.issues:
        if (issue.code, issue.message) == (code, message):
            issue.page_nums = sorted(set(issue.page_nums + nums))
            return
    report.issues.append(OcrIssue(page_nums=sorted(nums), code=code, message=message))


class ScanReader:
    def __init__(self, api_key: str, base_url: str, model: str):
        self.api_key = api_key
        self.base_url = base_url
        self.model = model
        self.unavailable: LLMClientError | None = None

    async def read(self, doc: ParsedDocument, data: bytes, report: OcrReport, *, on_page=None):
        name = doc.file_name
        sampled = report.sampled_pages
        if not sampled or self.unavailable:
            if self.unavailable:
                code, message = self.unavailable.code, self.unavailable.message
            elif doc.total_pages == 0:
                code, message = "OCR_NO_PAGES", "此 PDF 没有可识别的页面。"
            else:
                code, message = "OCR_DISABLED", "已关闭扫描件 OCR，已跳过此文件。"
            _issue(report, sampled, code, message)
            doc.warning = message
            yield "warn", f"{name}：{message}"
            return

        numbers = "、".join(str(n) for n in sampled)
        yield "info", f"{name} 共 {doc.total_pages} 页，准备识别物理页 {numbers}。"
        try:
            if IN_BROWSER:
                from pyodide_js import loadPackage
                await loadPackage("pymupdf")
                images = await run_cpu(render_scanned_pages_to_b64, data, len(sampled))
            else:
                images = await asyncio.get_running_loop().run_in_executor(
                    _RENDERER, render_scanned_pages_to_b64, data, len(sampled))
        except Exception:
            images = []
        missing = sorted(set(sampled) - {n for n, _ in images})
        if missing:
            _issue(report, missing, "OCR_RENDER_FAILED", "页面损坏或尺寸过大，无法按 150 DPI 生成图像。")
            if on_page:
                for n in missing:
                    await on_page(n, "failed", "页面未能渲染。")
            yield "warn", f"{name} 第 {'、'.join(map(str, missing))} 页未能渲染。"

        gate = asyncio.Semaphore(2)
        pages = []

        async def recognize(n, image):
            async with gate:
                if self.unavailable:
                    return n, "", self.unavailable
                report.requested_pages.append(n)
                if on_page:
                    await on_page(n, "requested", "正在请求图像转写。")
                try:
                    text = await ocr_image_to_text(self.api_key, self.base_url, self.model, image, n)
                    return n, _clean_text(text), None
                except LLMClientError as err:
                    if isinstance(err, VisionNotSupportedError) or err.code in (
                        "MISSING_API_KEY", "INVALID_API_KEY", "OCR_REQUEST_REJECTED", "RATE_LIMITED"
                    ):
                        self.unavailable = err
                    return n, "", err
                except Exception as err:
                    return n, "", LLMClientError("OCR_PAGE_ERROR", f"页识别失败（{type(err).__name__}）。")

        tasks = [asyncio.create_task(recognize(n, image)) for n, image in images]
        try:
            for done, future in enumerate(asyncio.as_completed(tasks), start=len(missing) + 1):
                n, text, err = await future
                prefix = f"{name} · 第 {n} 页（{done}/{len(sampled)}）"
                if err:
                    _issue(report, [n], err.code, err.message)
                    if on_page:
                        await on_page(n, "failed", err.message)
                    yield "warn", f"{prefix}：{err.message}"
                elif not any(c.isalnum() for c in text.replace("[illegible]", "")):
                    report.blank_pages.append(n)
                    if on_page:
                        await on_page(n, "blank", "模型未返回可辨文字。")
                    yield "warn", f"{prefix}：未识别出可辨文字。"
                else:
                    pages.append(PageChunk(page_num=n, text=text))
                    if on_page:
                        await on_page(n, "recognized", f"已取得 {len(text)} 个转写字符。")
                    yield "info", f"{prefix}：已识别 {len(text)} 个字符。"
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        report.blank_pages.sort()
        report.requested_pages.sort()
        if pages:
            apply_ocr_pages(doc, pages)
            report.recognized_pages = [p.page_num for p in doc.pages]
        elif isinstance(self.unavailable, VisionNotSupportedError):
            _issue(report, sampled, self.unavailable.code, self.unavailable.message)
            doc.warning = self.unavailable.message
        elif report.issues:
            doc.warning = "扫描件 OCR 未取得可用文字。" + report.issues[0].message
        else:
            doc.warning = "采样页均未识别出可辨文字，已跳过扫描件。"
