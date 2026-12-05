import re
from typing import NamedTuple

from .schemas import EvidenceCard, ParsedDocument, SourceQuote


# These are typesetting differences. Case, digits, signs, operators and punctuation stay significant.
_LIGATURES = dict(zip("ﬀﬁﬂﬃﬄﬅﬆ", ("ff", "fi", "fl", "ffi", "ffl", "st", "st")))
_LAYOUT = re.compile(r"(?P<wrap>(?<=[A-Za-z])-[ \t]*\r?\n[ \t]*(?=[a-z]))|"
                     r"(?P<soft>\u00ad(?:[ \t]*\r?\n[ \t]*)?)|\s+|[ﬀﬁﬂﬃﬄﬅﬆ]")
_WRAPPED_WORD = re.compile(r"(?<=[A-Za-z])-[ \t]*\r?\n[ \t]*(?=[a-z])")


class TextView(NamedTuple):
    text: str
    offsets: list[int]


def _layout_view(text: str, join_words: bool) -> TextView:
    pieces, offsets = [], []
    cursor = 0
    for match in _LAYOUT.finditer(text):
        start, end = match.span()
        pieces.append(text[cursor:start])
        offsets.extend(range(cursor, start))
        if match.lastgroup == "wrap":
            replacement = "" if join_words else "-"
        elif match.lastgroup == "soft":
            replacement = ""
        else:
            replacement = _LIGATURES.get(match[0], " ")
        pieces.append(replacement)
        offsets.extend([start] * len(replacement))
        cursor = end
    pieces.append(text[cursor:])
    offsets.extend(range(cursor, len(text)))
    return TextView("".join(pieces), offsets)


def _word_character(c: str) -> bool:
    return bool(c) and (c.isascii() and c.isalnum() or c == "_")


def _find_literal(text: str, quote: str) -> int:
    start = text.find(quote)
    while start >= 0:
        end = start + len(quote)
        before = text[start - 1] if start else ""
        after = text[end:end + 1]
        cuts_word = ((_word_character(before) and _word_character(quote[0]))
                     or (_word_character(after) and _word_character(quote[-1])))
        # A quote beginning inside a signed number or decimal would change its meaning.
        previous = text[:start].rstrip()[-1:] if quote[0].isdigit() else ""
        cuts_number = bool(previous) and (previous in "+-−±<>≤≥≠" or before == "."
                                          or (before == "," and start >= 2 and text[start - 2].isdigit()))
        if quote[-1].isdigit():
            tail = text[end:].lstrip()
            cuts_number |= tail.startswith(("%", "‰")) or bool(re.match(r"[.,]\d", text[end:]))
        elif quote[-1] in ".," and len(quote) > 1 and quote[-2].isdigit() and after.isdigit():
            cuts_number = True
        if not cuts_word and not cuts_number:
            return start
        start = text.find(quote, start + 1)
    return -1


def copy_source_quote(text: str, proposed: str) -> str | None:
    """Return the actual contiguous source slice, allowing only PDF layout differences."""
    quote = proposed.strip()
    if len(quote) < 12 or not any(c.isalnum() for c in quote):
        return None
    start = _find_literal(text, quote)
    if start >= 0:
        return text[start:start + len(quote)]

    # Most pages need only whitespace/ligature normalization. Some break a word at a line end.
    modes = (False, True) if _WRAPPED_WORD.search(text) or _WRAPPED_WORD.search(quote) else (False,)
    for join in modes:
        needle = _layout_view(quote, join).text.strip()
        if len(needle) < 12:
            continue
        page = _layout_view(text, join)
        start = _find_literal(page.text, needle)
        if start >= 0:
            return text[page.offsets[start]:page.offsets[start + len(needle) - 1] + 1]
    return None


def _source_in_document(quote: str, claimed_page: int, doc: ParsedDocument) -> SourceQuote | None:
    other_match = None
    for page in sorted(doc.pages, key=lambda p: p.page_num != claimed_page):
        excerpt = copy_source_quote(page.text, quote)
        if excerpt is None:
            continue
        source = SourceQuote(file_name=doc.file_name, page_num=page.page_num, verbatim_quote=excerpt)
        if page.page_num == claimed_page:
            return source
        if other_match is not None:
            return None
        other_match = source
    return other_match


def _verify_note(source: SourceQuote | None, claimed_page: int) -> str:
    if source is None:
        return "页段中未找到能唯一定位的连续原句"
    if source.page_num != claimed_page:
        return f"原句已定位，页码校准为 Page {source.page_num}"
    return "已逐字核对，摘录来自原文"


def verify_quote_in_document(quote: str, page_num: int, doc: ParsedDocument) -> tuple[bool, int, str]:
    source = _source_in_document(quote, page_num, doc)
    return bool(source), source.page_num if source else page_num, _verify_note(source, page_num)


def ground_evidence_card(card: EvidenceCard, docs_by_name: dict[str, ParsedDocument]) -> EvidenceCard:
    doc = docs_by_name.get(card.file_name)
    source = _source_in_document(card.verbatim_quote, card.page_num, doc) if doc else None
    card.verified = source is not None
    card.verify_note = _verify_note(source, card.page_num)
    if source is not None:
        card.page_num = source.page_num
        card.verbatim_quote = source.verbatim_quote
    return card
