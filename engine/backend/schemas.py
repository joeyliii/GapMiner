from typing import List, Literal, Optional
from pydantic import BaseModel, Field


ParseMethod = Literal["text", "ocr", "skipped"]


class PageChunk(BaseModel):
    page_num: int
    text: str


class ParsedDocument(BaseModel):
    file_name: str
    parse_method: ParseMethod = "text"
    total_pages: int = 0
    status: Literal["ok", "skipped_scanned", "skipped_error"] = "ok"
    warning: Optional[str] = None
    pages: List[PageChunk] = Field(default_factory=list)
    extracted_text: str = ""


class OcrIssue(BaseModel):
    page_nums: List[int]
    code: str
    message: str


class OcrReport(BaseModel):
    file_name: str
    total_pages: int
    sampled_pages: List[int]
    requested_pages: List[int] = Field(default_factory=list)
    recognized_pages: List[int] = Field(default_factory=list)
    blank_pages: List[int] = Field(default_factory=list)
    issues: List[OcrIssue] = Field(default_factory=list)


class EvidenceCard(BaseModel):
    card_id: str
    file_name: str
    page_num: int
    section: str = "Unknown"
    verbatim_quote: str
    summary_zh: str
    evidence_type: Literal["limitation", "finding", "conflict"] = "limitation"
    verified: bool = True
    verify_note: Optional[str] = None


class SourceQuote(BaseModel):
    file_name: str
    page_num: int
    verbatim_quote: str


class CitationIssue(BaseModel):
    claimed_quote: str
    reason: str
    passage_id: Optional[str] = None
    file_name: Optional[str] = None
    page_num: Optional[int] = None
    located_file: Optional[str] = None
    located_page: Optional[int] = None
    excerpt: Optional[str] = None


class CounterCheck(BaseModel):
    gap_id: str
    audit_status: Literal["audited", "unverified"] = "audited"
    counter_found: bool = False
    counter_card_ids: List[str] = Field(default_factory=list)
    counter_passages: List[str] = Field(default_factory=list)
    counter_sources: List[SourceQuote] = Field(default_factory=list)
    citation_issue: Optional[CitationIssue] = None
    correction_source: Optional[SourceQuote] = None
    correction_note: Optional[str] = None
    summary: str
    detail: str
    downgrade_reason: Optional[str] = None
    adjusted_scope: Optional[str] = None


class GapItem(BaseModel):
    gap_id: str
    title: str
    gap_type: Literal["method", "data", "scenario", "theory", "other"] = "scenario"
    gap_type_label: str = "场景与机制缺口"
    description: str
    supporting_card_ids: List[str] = Field(default_factory=list)
    confidence_level: Literal["high", "medium", "downgraded", "unverified"] = "high"


class TopicSuggestion(BaseModel):
    topic_id: str
    title_zh: str
    title_en: str
    gap_id: str
    gap_type_label: str
    confidence: Literal["high", "medium", "downgraded", "unverified"]
    confidence_label: str
    idea_alignment: str
    research_approach: str
    card_ids: List[str] = Field(default_factory=list)
    counter_check: CounterCheck


class DocumentSource(BaseModel):
    file_name: str
    upload_index: int
    member_indices: list[int] = Field(default_factory=list)


class Reduction(BaseModel):
    total_cards: int
    selected_card_ids: list[str]
    limit: int


class RestoreCoverage(BaseModel):
    original_valid_files: int
    original_cards: int
    missing_pages: dict[str, list[int]] = Field(default_factory=dict)
    excluded_card_ids: list[str] = Field(default_factory=list)
    omitted_support: dict[str, list[str]] = Field(default_factory=dict)


class SourceUpload(BaseModel):
    name: str
    size: int
    sha256: str


class AnalysisResult(BaseModel):
    history_id: str | None = None
    saved_at: str | None = None
    history_reused: bool = False
    history_save_warning: str | None = None
    source_uploads: list[SourceUpload] = Field(default_factory=list)
    mode: Literal["live", "demo"] = "live"
    idea: str = ""
    total_files: int = 0
    document_names: List[str] = Field(default_factory=list)
    document_sources: List[DocumentSource] = Field(default_factory=list)
    reduction: Optional[Reduction] = None
    restore_coverage: RestoreCoverage | None = None
    valid_files: int = 0
    skipped_files: List[dict] = Field(default_factory=list)
    processing_warnings: List[dict] = Field(default_factory=list)
    file_parse_methods: dict[str, ParseMethod] = Field(default_factory=dict)
    ocr_reports: List[OcrReport] = Field(default_factory=list)
    evidence_cards: List[EvidenceCard] = Field(default_factory=list)
    gaps: List[GapItem] = Field(default_factory=list)
    topics: List[TopicSuggestion] = Field(default_factory=list)
    all_downgraded: bool = False
    audit_token: str | None = None
    audit_rechecks: int = 0
    audit_retryable_topic_ids: list[str] = Field(default_factory=list)
