"""Ranker: scoring e top-10."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime
from typing import NamedTuple

from osservatorio_seo.models import Item

CATEGORY_BONUS: dict[str, int] = {
    "google_updates": 5,
    "google_docs_change": 10,
    "ai_overviews_llm_seo": 5,
    "ai_models": 3,
}
TOP_SIZE = 10
# Le modifiche alla documentazione hanno 30 punti di bonus: nei giorni in cui
# sono tante riempivano la top 10 anche con ritocchi da 2-3 stelle, tenendo
# fuori notizie da 5 (2026-12-21: 8 posti su 10).
MAX_DOC_CHANGES_IN_TOP = 3
MIN_DOC_CHANGE_IMPORTANCE_IN_TOP = 4


class RankedOutput(NamedTuple):
    top10: list[str]
    categories: dict[str, list[str]]


class Ranker:
    def __init__(self, doc_page_importance: dict[str, int] | None = None) -> None:
        """``doc_page_importance``: id -> importanza da config/doc_watcher.yml.

        Serve solo a parita' di punteggio tra modifiche alla documentazione:
        con tre soli posti in top 10, le Quality Rater Guidelines devono
        passare prima di una pagina minore.
        """
        self._doc_page_importance = doc_page_importance or {}

    def rank(self, items: list[Item]) -> RankedOutput:
        scored = [(item, self._score(item)) for item in items]
        scored.sort(key=lambda t: (t[1], self._doc_priority(t[0])), reverse=True)

        top10 = [item.id for item in self._select_top([item for item, _ in scored])]

        by_cat: dict[str, list[str]] = defaultdict(list)
        for item, _ in scored:
            by_cat[item.category].append(item.id)

        return RankedOutput(top10=top10, categories=dict(by_cat))

    def _doc_priority(self, item: Item) -> int:
        if item.doc_change is None:
            return 0
        return self._doc_page_importance.get(item.doc_change.page_id, 0)

    @staticmethod
    def _select_top(ranked: list[Item]) -> list[Item]:
        """Prime notizie in ordine di punteggio, con un limite ai doc-change.

        Quelli esclusi rientrano in coda solo se avanzano posti: in un giorno
        con poche notizie la home non deve restare mezza vuota.
        """
        selected: list[Item] = []
        excluded: list[Item] = []
        doc_changes = 0
        for item in ranked:
            if item.is_doc_change:
                if (
                    item.importance < MIN_DOC_CHANGE_IMPORTANCE_IN_TOP
                    or doc_changes >= MAX_DOC_CHANGES_IN_TOP
                ):
                    excluded.append(item)
                    continue
                doc_changes += 1
            selected.append(item)
        return [*selected, *excluded][:TOP_SIZE]

    @staticmethod
    def _score(item: Item) -> int:
        now = datetime.now(UTC)
        age_hours = (now - item.published_at).total_seconds() / 3600
        freshness = 5 if age_hours < 6 else (2 if age_hours < 24 else 0)
        doc_bonus = 20 if item.is_doc_change else 0
        cat_bonus = CATEGORY_BONUS.get(item.category, 0)
        return item.importance * 10 + item.source.authority + freshness + doc_bonus + cat_bonus
