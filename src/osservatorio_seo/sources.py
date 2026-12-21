"""Policy editoriali sulle fonti.

Definisce regole trasversali che sovrascrivono il giudizio del summarizer AI
quando necessario per motivi di autorevolezza / governance editoriale.
"""

from __future__ import annotations

# Tutte le fonti ufficiali Google, usate per la sezione aggiornamenti Google.
GOOGLE_SOURCE_IDS: frozenset[str] = frozenset(
    {
        "google_search_central_blog",
        "google_search_status_dashboard",
        "google_deepmind_blog",
        "web_dev",
        "chrome_developers_blog",
        "searchliaison_x",
    }
)

# Fonti ufficiali di Google Search: qualsiasi contenuto pubblicato da queste
# fonti e' considerato critical by design (importance=5), indipendentemente dal
# giudizio del summarizer, perche' sono la sorgente canonica su algoritmo,
# crawling, indicizzazione e documentazione. DeepMind, Chrome e web.dev sono
# fuori: parlano anche di biologia, codec video, estensioni del browser, e il
# 5 automatico li portava in home e pagava una deep analysis per ciascuno.
GOOGLE_SEARCH_SOURCE_IDS: frozenset[str] = frozenset(
    {
        "google_search_central_blog",
        "google_search_status_dashboard",
        "searchliaison_x",
    }
)

# Tag che identificano item di tipo "evento" (conferenze, meetup,
# Search Central Live, ecc.). Gli annunci di eventi NON devono ereditare
# il bump a 5 stelle anche se provengono da Google Search: sono info di
# networking, non cambi operativi all'algoritmo o alla documentazione.
EVENT_TAGS: frozenset[str] = frozenset(
    {
        "event",
        "events",
        "seo_event",
        "seo_events",
        "google_event",
        "google_events",
        "search_central_live",
        "conference",
        "meetup",
        "seo_community",
    }
)


def is_google_source(source_id: str) -> bool:
    return source_id in GOOGLE_SOURCE_IDS


def is_event_item(tags: list[str] | None) -> bool:
    if not tags:
        return False
    return bool({t.lower() for t in tags} & EVENT_TAGS)


def override_importance(
    source_id: str,
    ai_importance: int,
    tags: list[str] | None = None,
    authority: int | None = None,
) -> int:
    """Restituisce l'importance finale considerando le policy editoriali.

    Google Search → sempre 5, TRANNE per annunci di eventi (Search Central Live,
    conferenze, meetup) dove rispettiamo il giudizio AI. Per tutte le altre
    fonti rispettiamo il giudizio AI, con un tetto (D8): una fonte con
    autorevolezza <= 7 non puo' ricevere importance 5, riservata a fonti
    sufficientemente autorevoli per meritare il massimo rilievo editoriale.
    """
    if source_id in GOOGLE_SEARCH_SOURCE_IDS:
        if is_event_item(tags):
            return ai_importance
        return 5
    if authority is not None and authority <= 7 and ai_importance > 4:
        return 4
    return ai_importance
