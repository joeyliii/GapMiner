"""Reconcile an exported report's claims with the pages recovered this time."""
from .audit import pending
from .schemas import EvidenceCard, GapItem, ParsedDocument, RestoreCoverage, TopicSuggestion


def apply_restore_coverage(
    valid_count: int,
    recognized: dict[str, set[int]],
    docs: list[ParsedDocument],
    cards: list[EvidenceCard],
    gaps: list[GapItem],
    topics: list[TopicSuggestion],
) -> RestoreCoverage:
    available_pages = {doc.file_name: {p.page_num for p in doc.pages} for doc in docs}
    verified = {card.card_id for card in cards if card.verified}
    coverage = RestoreCoverage(
        original_valid_files=valid_count,
        original_cards=len(cards),
        excluded_card_ids=[card.card_id for card in cards if not card.verified],
    )
    for name, previous in recognized.items():
        missing = previous - available_pages.get(name, set())
        if missing:
            coverage.missing_pages[name] = sorted(missing)
    for gap in gaps:
        gap.supporting_card_ids = [cid for cid in gap.supporting_card_ids if cid in verified]
    for topic in topics:
        omitted = [cid for cid in topic.card_ids if cid not in verified]
        if omitted:
            coverage.omitted_support[topic.topic_id] = omitted
            topic.card_ids = [cid for cid in topic.card_ids if cid in verified]
        if not topic.card_ids:
            _, topic.counter_check = pending(topic.gap_id, "本次可读原文中没有恢复该选题的支撑引文。")
    return coverage
