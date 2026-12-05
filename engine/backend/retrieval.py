"""Rank overlapping passages from the whole batch for each candidate gap."""
import math
import re
from collections import Counter
from dataclasses import dataclass
from itertools import zip_longest

from .schemas import ParsedDocument


STOPWORDS = set("the and for with that this from are was were have has into than "
                "their paper research study studies using based what whether".split())
WORDS = re.compile(r"[A-Za-z0-9]+|[\u3400-\u9fff]+")
COUNTER_CUES = re.compile(
    r"\b(?:follow[- ]?up|longitudinal|cohort|years?|months?|replicat\w*|"
    r"evaluat\w*|however|although|contrary|already)\b|随访|追踪|纵向|复现|对照|已有|然而", re.I
)


def _terms(text: str) -> set[str]:
    terms = set()
    for word in WORDS.findall(text.lower()):
        if word.isascii():
            if len(word) > 1 and word not in STOPWORDS:
                terms.add(word)
        else:
            terms.update(word[i:i + 2] for i in range(max(1, len(word) - 1)))
    return terms


@dataclass
class Window:
    file_name: str
    page_num: int
    start: int
    excerpt: str
    terms: set[str]
    cue_hits: int


def _windows(documents: list[ParsedDocument], limit: int) -> list[Window]:
    windows = []
    for doc in documents:
        for page in doc.pages:
            last = max(0, len(page.text) - limit)
            starts = [*range(0, last, max(1, limit // 2)), last]
            for start in starts:
                excerpt = page.text[start:start + limit]
                windows.append(Window(doc.file_name, page.page_num, start, excerpt,
                                      _terms(excerpt), min(4, len(COUNTER_CUES.findall(excerpt)))))
    return windows


def retrieve_passages(gaps: list[dict], topics: list[dict], documents: list[ParsedDocument],
                      max_passages: int = 12, max_chars_per_passage: int = 1200,
                      cards: list[dict] | None = None) -> list[dict]:
    if not gaps or not documents or max_passages <= 0 or max_chars_per_passage <= 0:
        return []
    windows = _windows(documents, max_chars_per_passage)
    frequency = Counter(term for window in windows for term in window.terms)
    weights = {term: 1 + math.log((1 + len(windows)) / (1 + count))
               for term, count in frequency.items()}
    card_terms = {c["card_id"]: _terms(c["verbatim_quote"]) for c in cards or []}

    # Each candidate gets turns in the common budget. Its original-language citations
    # also supply vocabulary when the proposed gap and the source use different languages.
    rankings = []
    for gap in gaps:
        titles = [str(gap.get("title", "")), str(gap.get("description", ""))]
        for topic in topics:
            if topic.get("gap_id") == gap.get("gap_id"):
                titles.extend([str(topic.get("title_en", "")), str(topic.get("title_zh", ""))])
        query = _terms(" ".join(titles))
        references = set()
        refs = gap.get("supporting_card_ids")
        for cid in refs if isinstance(refs, list) else []:
            if isinstance(cid, str):
                references.update(card_terms.get(cid, ()))

        def score(i):
            window = windows[i]
            direct = math.fsum(weights[t] for t in window.terms & query)
            related = len(window.terms & references)
            return direct + min(3, related * 0.15) + window.cue_hits

        rankings.append(sorted(range(len(windows)), key=score, reverse=True))

    # Take each gap's best hit, cover different papers when the budget permits,
    # then fill remaining slots in per-gap rank order.
    interleaved = list(dict.fromkeys(i for turn in zip_longest(*rankings) for i in turn if i is not None))
    best_by_paper = {}
    for i in interleaved:
        best_by_paper.setdefault(windows[i].file_name, i)
    first_hits = [ranking[0] for ranking in rankings if ranking]
    chosen = list(dict.fromkeys([*first_hits, *best_by_paper.values(), *interleaved]))[:max_passages]
    results = []
    for i in chosen:
        window = windows[i]
        results.append({"passage_id": f"P{len(results) + 1}", "file_name": window.file_name,
                        "page_num": window.page_num, "start": window.start, "excerpt": window.excerpt})
    return results
