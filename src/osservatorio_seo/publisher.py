"""Publisher: scrive feed.json, archivi, e genera HTML SSG verso site/."""

from __future__ import annotations

import csv
import json
import re
import shutil
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from osservatorio_seo import doc_changes as dc
from osservatorio_seo import topic_pages as tp
from osservatorio_seo.models import Feed, Item, Pillar, Source
from osservatorio_seo.patents.models import THEMES, Patent
from osservatorio_seo.ranker import Ranker
from osservatorio_seo.renderer import HtmlRenderer
from osservatorio_seo.seo import (
    SITE_URL,
    canonical,
    is_indexable,
)
from osservatorio_seo.seo import (
    category_path as make_category_path,
)
from osservatorio_seo.slug import make_unique_slug
from osservatorio_seo.sources import is_google_source

if TYPE_CHECKING:
    from osservatorio_seo.config import DocWatcherPage


# ============================================================================
# Module-level helpers per SSG rendering
# ============================================================================

_CATEGORY_LABELS: dict[str, str] = {
    "google_updates": "Google Updates",
    "google_docs_change": "Google Docs Change ⚠️",
    "ai_models": "AI Models",
    "ai_overviews_llm_seo": "AI Overviews & LLM SEO",
    "technical_seo": "Technical SEO",
    "content_eeat": "Content & E-E-A-T",
    "tools_platforms": "Tools & Platforms",
    "industry_news": "Industry News",
}

# D7: title dedicati per singole hub di categoria, ottimizzati per query
# specifiche. Le categorie non elencate qui ricadono sul pattern generico
# "<Label> — Osservatorio SEO".
_CATEGORY_PAGE_TITLES: dict[str, str] = {
    "google_updates": "Aggiornamenti Google Search: core update, spam update e novità",
}

# Marcatori ASCII, non nomi di icone Material: quel font e' variabile
# (wght 100..700, FILL 0..1) e veniva caricato su tutte le pagine per otto
# glifi decorativi, accanto a un'etichetta di categoria gia' scritta in
# chiaro. Questi costano zero byte e stanno nell'estetica da terminale.
_CATEGORY_ICONS: dict[str, str] = {
    "google_updates": "~",
    "google_docs_change": "!",
    "ai_models": "*",
    "ai_overviews_llm_seo": "+",
    "technical_seo": "#",
    "content_eeat": "\u00b6",
    "tools_platforms": "%",
    "industry_news": "@",
}

_MONTH_LABELS: dict[int, str] = {
    1: "Gennaio",
    2: "Febbraio",
    3: "Marzo",
    4: "Aprile",
    5: "Maggio",
    6: "Giugno",
    7: "Luglio",
    8: "Agosto",
    9: "Settembre",
    10: "Ottobre",
    11: "Novembre",
    12: "Dicembre",
}

_DAY_LABELS: dict[int, str] = {
    0: "Lunedì",
    1: "Martedì",
    2: "Mercoledì",
    3: "Giovedì",
    4: "Venerdì",
    5: "Sabato",
    6: "Domenica",
}

_ROME_TZ = ZoneInfo("Europe/Rome")

_TYPE_LABELS: dict[str, str] = {
    "official": "UFFICIALE",
    "media": "MEDIA",
    "independent": "INDIPENDENTE",
    "tool_vendor": "TOOL VENDOR",
    "social": "SOCIAL",
}


def format_date_it(dt: datetime, fmt: str) -> str:
    """strftime indipendente dalla locale di sistema, per formati in italiano.

    ``%A`` e ``%B`` (nome giorno/mese esteso) dipendono dalla locale del
    processo: sui runner di GitHub Actions non c'e' una locale it_IT
    installata, quindi strftime produce nomi in inglese ("Sunday", "April").
    Qui vengono sostituiti con ``_DAY_LABELS``/``_MONTH_LABELS`` prima di
    delegare il resto del formato (numerico, non locale-dipendente) a
    strftime.
    """
    fmt = fmt.replace("%A", _DAY_LABELS[dt.weekday()]).replace("%B", _MONTH_LABELS[dt.month])
    return dt.strftime(fmt)


def _meta_description(text: str, max_len: int = 155) -> str:
    """Taglia una descrizione a ``max_len`` caratteri sull'ultimo spazio.

    Un taglio secco a lunghezza fissa spezza le parole a meta' circa la
    meta' delle volte sui summary reali dell'archivio; qui si torna indietro
    fino all'ultimo spazio cosi' la descrizione finisce sempre a fine parola.
    """
    text = (text or "").strip()
    if len(text) <= max_len:
        return text
    truncated = text[:max_len]
    last_space = truncated.rfind(" ")
    if last_space > 0:
        truncated = truncated[:last_space]
    return truncated.rstrip(" ,;:.") + "…"


# Righe massime della famiglia brevettuale nella scheda /brevetti/<numero>/.
FAMILY_MAX_ROWS = 12


def _stars(importance: int) -> str:
    return "★" * importance + "☆" * (5 - importance)


def _short_id(item: Item) -> str:
    src = item.raw_hash or item.id or ""
    m = re.sub(r"[^a-zA-Z0-9]", "", src)
    return (m[-4:] or "0000").upper()


def _build_search_blob(item: Item) -> str:
    parts = [
        item.title_it or "",
        item.title_original or "",
        item.summary_it or "",
        " ".join(item.tags or []),
        item.source.name if item.source else "",
        item.source.id if item.source else "",
        item.category or "",
        item.url or "",
    ]
    blob = " ".join(parts)
    return re.sub(r"[_\-/]+", " ", blob).lower()


def _relative_date(published: datetime) -> str:
    now = datetime.now(UTC)
    diff = now - published
    secs = diff.total_seconds()
    if secs < 60:
        return "adesso"
    if secs < 3600:
        return f"{int(secs // 60)} min fa"
    if secs < 86400:
        return f"{int(secs // 3600)} h fa"
    days = int(secs // 86400)
    if days < 2:
        return "ieri"
    if days < 7:
        return f"{days} giorni fa"
    local = published.astimezone(_ROME_TZ)
    return f"{local.day} {_MONTH_LABELS[local.month].lower()} {local.year}"


def _absolute_date(published: datetime) -> str:
    return format_date_it(published.astimezone(_ROME_TZ), "%A %-d %B %Y, %H:%M")


def _resolve_article_link(
    item: Item,
    item_idx: dict[str, dict[str, Any]],
    item_slugs: dict[str, str],
    day_iso: str,
    doc_links: dict[str, str] | None = None,
) -> tuple[str, bool]:
    """URL e flag "e' interna" per un item, indipendentemente da quale
    giorno dell'archivio provenga.

    Le modifiche del Doc Watcher (``doc_links``) vanno sempre alla loro pagina
    in /modifiche/, che ha riassunto e diff: condividono tutte l'URL della
    pagina sorvegliata, quindi non hanno una pagina articolo propria.

    Prima cerca in ``item_idx`` (da ``_build_item_index()``, copre tutto
    l'archivio): senza questo, un item pubblicato in un giorno diverso da
    quello corrente risultava sempre linkato all'URL esterno della fonte
    anche se aveva gia' una pagina propria. Ricade su ``item_slugs`` (solo
    item del giorno corrente) per i casi in cui l'archivio non contiene
    ancora il file di oggi (es. nei test che chiamano publish_ssg senza
    prima scrivere l'archivio).
    """
    if doc_links and item.id in doc_links:
        return doc_links[item.id], True
    meta = item_idx.get(item.id)
    if meta:
        return meta["site_path"], True
    if is_indexable(item) and item.id in item_slugs:
        y, m, d = day_iso.split("-")
        return f"/archivio/{y}/{m}/{d}/{item_slugs[item.id]}/", True
    return item.url, False


def _safe_hostname(url: str) -> str:
    try:
        return urlparse(url).hostname or url
    except Exception:
        return url


_RELATED_WINDOW_DAYS = 30
_RELATED_MIN = 3
_RELATED_MAX = 5


def _related_articles(
    item_idx: dict[str, dict[str, Any]],
    item_id: str,
    category: str,
    tags: list[str],
    day_iso: str,
) -> list[dict[str, Any]]:
    """Articoli correlati: stesso tag o categoria, pubblicati nei 30 giorni
    precedenti la data dell'articolo (non "oggi" del rebuild), cosi' la
    sezione resta ancorata al contesto storico della pagina invece di
    rincorrere a ogni rebuild i contenuti piu' recenti dell'intero archivio.
    Non guarda mai avanti nel tempo rispetto all'articolo.

    Se tag/categoria nella finestra di 30 giorni non bastano a raggiungere il
    minimo di 3, si allarga a tutto l'archivio precedente (sempre stesso tag
    o categoria) prima di lasciare la sezione con meno di 3 elementi.
    """
    ref_date = datetime.strptime(day_iso, "%Y-%m-%d")
    window_start_iso = (ref_date - timedelta(days=_RELATED_WINDOW_DAYS)).strftime("%Y-%m-%d")
    tag_set = set(tags)

    def matches(meta: dict[str, Any]) -> bool:
        return meta["category"] == category or tag_set.intersection(meta.get("tags") or [])

    candidates = [
        {**meta, "id": iid}
        for iid, meta in item_idx.items()
        if iid != item_id and meta["date"] <= day_iso and matches(meta)
    ]
    candidates.sort(key=lambda meta: meta["date"], reverse=True)

    windowed = [meta for meta in candidates if meta["date"] >= window_start_iso]
    selected = windowed[:_RELATED_MAX]
    if len(selected) < _RELATED_MIN:
        selected_ids = {meta["id"] for meta in selected}
        for meta in candidates:
            if len(selected) >= _RELATED_MIN:
                break
            if meta["id"] not in selected_ids:
                selected.append(meta)
                selected_ids.add(meta["id"])

    return [{"title": meta["title"], "path": meta["site_path"]} for meta in selected[:_RELATED_MAX]]


def _build_tracker_trends_table(snapshot: Any) -> list[dict[str, Any]]:
    """Ultimo punto di Google Trends per keyword, IT vs Mondo, IT decrescente.

    Stessa logica della tabella che tracker-charts.js costruisce lato client
    (usata li' come fallback quando il canvas non ha senso su schermi
    piccoli): qui serve a mettere gli stessi numeri nell'HTML servito, cosi'
    esistono anche per crawler e client senza JS (D11).
    """
    trends_it = snapshot.trends_it
    trends_global = snapshot.trends_global
    if not trends_it.keywords or not trends_it.points:
        return []
    last_it = trends_it.points[-1].values
    last_global = trends_global.points[-1].values if trends_global.points else {}
    ranked = sorted(trends_it.keywords, key=lambda kw: last_it.get(kw, 0), reverse=True)
    return [
        {"keyword": kw, "it": last_it.get(kw, 0), "global": last_global.get(kw, 0)} for kw in ranked
    ]


def _tracker_trends_warning(snapshot: Any) -> str | None:
    """Messaggio da mostrare quando la tabella Google Trends (IT) e' vuota.

    Senza questo, la sezione resta silenziosamente senza dati: D11 chiede
    di riportare il vero ``status_message`` di DataForSEO (rate limit,
    credito esaurito, keyword non valide, ...) invece di lasciare il
    lettore senza spiegazione. ``metadata.warnings`` lo contiene gia'
    (vedi TrackerCollector._fetch_trends), va solo estratto e mostrato.
    """
    if snapshot.trends_it.keywords and snapshot.trends_it.points:
        return None
    for w in snapshot.metadata.warnings:
        if w.startswith("google_trends(geo=IT)"):
            _, _, detail = w.partition(": ")
            return detail or w
    return "dati non disponibili per questa settimana"


def _tracker_csv_rows(snapshot: Any) -> list[tuple[str, str, str, str]]:
    """Appiattisce lo snapshot in righe (scope, sezione, chiave, valore)."""
    rows: list[tuple[str, str, str, str]] = []
    for scope, top10 in (("it", snapshot.top10_it), ("global", snapshot.top10_global)):
        for entry in top10:
            rows.append((scope, "top10_rank", entry.domain, str(entry.rank)))
    for scope, platforms in (
        ("it", snapshot.ai_platforms_it),
        ("global", snapshot.ai_platforms_global),
    ):
        for p in platforms:
            rows.append(
                (scope, "ai_platform_rank", p.label, str(p.rank) if p.rank is not None else "")
            )
            rows.append((scope, "ai_platform_bucket", p.label, p.bucket))
    for scope, trends in (("it", snapshot.trends_it), ("global", snapshot.trends_global)):
        for kw, avg in trends.averages.items():
            rows.append((scope, "trends_avg", kw, str(avg)))
    for scope, industry in (("it", snapshot.industry_it), ("global", snapshot.industry_global)):
        for i in industry:
            rows.append((scope, "industry_pct", i.industry, str(i.pct)))
    for scope, os_list in (("it", snapshot.os_it), ("global", snapshot.os_global)):
        for o in os_list:
            rows.append((scope, "os_pct", o.os, str(o.pct)))
    for scope, bh in (("it", snapshot.bot_human_it), ("global", snapshot.bot_human_global)):
        if bh.points:
            last = bh.points[-1]
            rows.append((scope, "bot_human_pct", "human", str(last.human_pct)))
            rows.append((scope, "bot_human_pct", "bot", str(last.bot_pct)))
    return rows


def _write_tracker_csv(snapshot: Any, path: Path) -> None:
    """Esporta lo snapshot in CSV long-format (D11): scope,section,key,value."""
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["scope", "section", "key", "value"])
        writer.writerows(_tracker_csv_rows(snapshot))


# ============================================================================
# Publisher
# ============================================================================


def _day_label(day_iso: str) -> str:
    """``2026-11-19`` -> ``19 novembre 2026``."""
    y, m, d = day_iso.split("-")
    return f"{int(d)} {_MONTH_LABELS[int(m)].lower()} {y}"


def _doc_change_title(r: dc.DocChangeRecord) -> str:
    """Titolo della modifica, senza il prefisso ⚠️ del feed."""
    if r.item and r.item.title_it:
        return r.item.title_it.lstrip("⚠️").strip() or r.page_name
    return f"Modifica a {r.page_name}"


class Publisher:
    def __init__(
        self,
        data_dir: Path,
        archive_dir: Path,
        site_data_dir: Path | None = None,
        topics_dir: Path | None = None,
    ) -> None:
        self._data_dir = Path(data_dir)
        # Pagine sui temi (guide scritte a mano): content/temi/ accanto a data/.
        self._topics_dir = (
            Path(topics_dir) if topics_dir else self._data_dir.parent / tp.CONTENT_DIR
        )
        self._archive_dir = Path(archive_dir)
        self._site_data_dir = Path(site_data_dir) if site_data_dir else None
        self._doc_change_cache: list[dc.DocChangeRecord] | None = None
        self._doc_page_names: dict[str, tuple[str, str]] = {}
        self._doc_page_importance: dict[str, int] = {}

    def publish(self, feed: Feed) -> Feed:
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._archive_dir.mkdir(parents=True, exist_ok=True)

        date_str = feed.generated_at_local.strftime("%Y-%m-%d")
        archive_file = self._archive_dir / f"{date_str}.json"
        merged_feed = self._preserve_doc_changes(feed, archive_file)

        feed_json = merged_feed.model_dump_json(indent=2)
        feed_file = self._data_dir / "feed.json"
        feed_file.write_text(feed_json, encoding="utf-8")

        archive_file.write_text(feed_json, encoding="utf-8")

        # Indice archivio: elenco ordinato di tutte le date disponibili
        archive_index = self._build_archive_index()
        archive_index_file = self._archive_dir / "index.json"
        archive_index_file.write_text(json.dumps(archive_index, indent=2), encoding="utf-8")

        if self._site_data_dir:
            self._site_data_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(feed_file, self._site_data_dir / "feed.json")

            # Copia l'intera dir archive nel site/ per servirla da Cloudflare Pages
            site_archive_dir = self._site_data_dir / "archive"
            site_archive_dir.mkdir(parents=True, exist_ok=True)
            for src in self._archive_dir.glob("*.json"):
                shutil.copy2(src, site_archive_dir / src.name)

        return merged_feed

    def _preserve_doc_changes(self, feed: Feed, archive_file: Path) -> Feed:
        """Conserva i doc-change item gia' pubblicati nello stesso giorno.

        I doc-change item compaiono solo nel run che rileva la modifica. Senza
        questa logica un secondo run nello stesso giorno riscriverebbe l'archivio
        del giorno cancellando la notizia (lo state e' gia' "consumato", quindi
        la modifica non viene piu' rilevata). Qui i doc-change item presenti
        nell'archivio esistente ma assenti dal feed corrente vengono reiniettati.
        """
        if not archive_file.exists():
            return feed
        try:
            existing = Feed.model_validate_json(archive_file.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return feed

        current_ids = {i.id for i in feed.items}
        preserved = [i for i in existing.items if i.is_doc_change and i.id not in current_ids]
        if not preserved:
            return feed

        merged_items = [*feed.items, *preserved]
        merged_categories = {k: list(v) for k, v in feed.categories.items()}
        for item in preserved:
            ids = merged_categories.setdefault(item.category, [])
            if item.id not in ids:
                ids.append(item.id)
        return feed.model_copy(update={"items": merged_items, "categories": merged_categories})

    def _build_archive_index(self) -> list[dict[str, str]]:
        """Ritorna la lista di tutte le date archivio disponibili, ordine desc."""
        entries: list[dict[str, str]] = []
        for path in self._archive_dir.glob("*.json"):
            if path.stem == "index":
                continue
            entries.append({"date": path.stem, "file": path.name})
        entries.sort(key=lambda e: e["date"], reverse=True)
        return entries

    def publish_config_snapshot(
        self,
        sources: list[Source],
        doc_pages: list[DocWatcherPage],
    ) -> Path:
        """Scrive uno snapshot leggibile del config (fonti + doc watcher pages)."""
        self._data_dir.mkdir(parents=True, exist_ok=True)
        snapshot = {
            "sources": [
                {
                    "id": s.id,
                    "name": s.name,
                    "type": s.type,
                    "authority": s.authority,
                    "fetcher": s.fetcher,
                    "url": s.feed_url or s.target_url or "",
                    "category_hint": s.category_hint,
                    "enabled": s.enabled,
                }
                for s in sources
            ],
            "doc_watcher_pages": [
                {
                    "id": p.id,
                    "name": p.name,
                    "url": p.url,
                    "type": p.type,
                    "importance": p.importance,
                    "category": p.category,
                }
                for p in doc_pages
            ],
        }
        target = self._data_dir / "config_snapshot.json"
        target.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")
        if self._site_data_dir:
            self._site_data_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, self._site_data_dir / "config_snapshot.json")
        return target

    # ========================================================================
    # SSG entrypoint + helpers
    # ========================================================================

    def publish_ssg(
        self,
        feed: Feed,
        sources: list[Source],
        doc_pages: list[DocWatcherPage],
        templates_dir: Path,
        site_dir: Path,
        *,
        allow_indexing: bool = False,
    ) -> None:
        """Genera tutti gli HTML SSG (homepage, snapshot, articoli, hub, docs,
        sitemap, feed.xml, robots.txt, top-settimana) dentro ``site_dir``.

        Articoli singoli vengono generati solo per ``item.importance >= 4``
        per mantenere il numero di file sotto i limiti free di Cloudflare.

        Usata dalla pipeline quotidiana, dove c'e' un solo feed da pubblicare:
        equivale a ``publish_day`` + ``publish_global`` sullo stesso feed. Per
        rigenerare l'intero archivio (molti feed, un solo stato globale
        finale) usa quei due metodi separatamente — vedi scripts/rebuild_seo_html.py.
        """
        renderer = HtmlRenderer(templates_dir, static_dir=site_dir)
        site_dir.mkdir(parents=True, exist_ok=True)
        self._set_doc_pages(doc_pages)

        day_iso = feed.generated_at_local.strftime("%Y-%m-%d")
        item_slugs = self._compute_item_slugs(feed, day_iso)

        self._ssg_homepage(renderer, feed, site_dir, allow_indexing, item_slugs, day_iso)
        self._ssg_snapshot(renderer, feed, site_dir, allow_indexing, item_slugs, day_iso)
        self._ssg_articles(renderer, feed, site_dir, allow_indexing, item_slugs, day_iso)
        self._ssg_archive_hubs(renderer, site_dir, allow_indexing)
        self._ssg_category_tag_hubs(renderer, feed, site_dir, allow_indexing, item_slugs, day_iso)
        self._ssg_docs_and_about(renderer, sources, doc_pages, site_dir, allow_indexing)
        self._ssg_dossiers(renderer, site_dir, allow_indexing)
        self._ssg_patents(renderer, site_dir, allow_indexing)
        self._ssg_doc_changes(renderer, doc_pages, site_dir, allow_indexing)
        self._ssg_tracker(renderer, site_dir, allow_indexing)
        self._ssg_seo_assets(renderer, feed, site_dir, allow_indexing, item_slugs, day_iso)
        self._ssg_top_week(renderer, feed, site_dir, allow_indexing, item_slugs, day_iso)

    def _compute_item_slugs(self, feed: Feed, day_iso: str) -> dict[str, str]:
        """Slug univoci per gli item indicizzabili di ``feed`` non gia' pubblicati prima di ``day_iso``."""
        # URL gia' pubblicati (con pagina propria) in un giorno precedente:
        # non generare una seconda pagina per lo stesso URL (es. una fonte
        # ripubblica/aggiorna un articolo vecchio senza cambiarne l'URL).
        urls_published_before_today = {
            meta["url"] for meta in self._build_item_index().values() if meta["date"] < day_iso
        }
        existing_slugs: set[str] = set()
        item_slugs: dict[str, str] = {}
        for item in feed.items:
            if not is_indexable(item):
                continue
            if item.url in urls_published_before_today:
                continue
            slug = make_unique_slug(item.title_it, existing_slugs)
            existing_slugs.add(slug)
            item_slugs[item.id] = slug
        return item_slugs

    def publish_day(
        self,
        feed: Feed,
        templates_dir: Path,
        site_dir: Path,
        *,
        allow_indexing: bool = False,
    ) -> None:
        """Genera SOLO le pagine specifiche di questo giorno: snapshot + articoli.

        Usato da scripts/rebuild_seo_html.py per rigenerare l'archivio: a
        differenza di homepage/hub/sitemap/tracker (che riflettono lo stato
        completo e vanno ricalcolati una sola volta, vedi ``publish_global``),
        lo snapshot e gli articoli di un giorno sono permanenti e vanno
        scritti una volta per ciascun giorno archiviato.
        """
        renderer = HtmlRenderer(templates_dir, static_dir=site_dir)
        site_dir.mkdir(parents=True, exist_ok=True)
        day_iso = feed.generated_at_local.strftime("%Y-%m-%d")
        item_slugs = self._compute_item_slugs(feed, day_iso)

        self._ssg_snapshot(renderer, feed, site_dir, allow_indexing, item_slugs, day_iso)
        self._ssg_articles(renderer, feed, site_dir, allow_indexing, item_slugs, day_iso)

    def publish_global(
        self,
        feed: Feed,
        sources: list[Source],
        doc_pages: list[DocWatcherPage],
        templates_dir: Path,
        site_dir: Path,
        *,
        allow_indexing: bool = False,
    ) -> None:
        """Genera tutto cio' che dipende dallo stato COMPLETO, non da un giorno singolo.

        Idempotente rispetto all'archivio completo (ogni sotto-funzione
        rilegge da disco tutto cio' che le serve): va chiamata UNA VOLTA con
        il feed piu' recente, non una volta per ogni giorno archiviato —
        altrimenti rilegge e riscrive homepage/hub/sitemap/tracker/dossier
        una volta per ogni giorno, un lavoro sprecato che cresce con la
        dimensione dell'archivio (vedi scripts/rebuild_seo_html.py, dove
        prima girava dentro il loop di ``publish_ssg``).
        """
        renderer = HtmlRenderer(templates_dir, static_dir=site_dir)
        site_dir.mkdir(parents=True, exist_ok=True)
        self._set_doc_pages(doc_pages)
        day_iso = feed.generated_at_local.strftime("%Y-%m-%d")
        item_slugs = self._compute_item_slugs(feed, day_iso)

        self._ssg_homepage(renderer, feed, site_dir, allow_indexing, item_slugs, day_iso)
        self._ssg_archive_hubs(renderer, site_dir, allow_indexing)
        self._ssg_category_tag_hubs(renderer, feed, site_dir, allow_indexing, item_slugs, day_iso)
        self._ssg_docs_and_about(renderer, sources, doc_pages, site_dir, allow_indexing)
        self._ssg_dossiers(renderer, site_dir, allow_indexing)
        self._ssg_patents(renderer, site_dir, allow_indexing)
        self._ssg_doc_changes(renderer, doc_pages, site_dir, allow_indexing)
        self._ssg_tracker(renderer, site_dir, allow_indexing)
        self._ssg_seo_assets(renderer, feed, site_dir, allow_indexing, item_slugs, day_iso)
        self._ssg_top_week(renderer, feed, site_dir, allow_indexing, item_slugs, day_iso)

    # --- Homepage / snapshot ---

    def _build_card_ctx(
        self, item: Item, day_iso: str, item_slugs: dict[str, str]
    ) -> dict[str, Any]:
        y, m, d = day_iso.split("-")
        doc_links = self._doc_change_links()
        if item.id in doc_links:
            article_url = doc_links[item.id]
            is_internal = True
        elif is_indexable(item) and item.id in item_slugs:
            article_url = f"/archivio/{y}/{m}/{d}/{item_slugs[item.id]}/"
            is_internal = True
        else:
            article_url = item.url
            is_internal = False
        return {
            "item": item.model_dump(mode="json"),
            "search_blob": _build_search_blob(item),
            "short_id": _short_id(item),
            "relative_date": _relative_date(item.published_at),
            "absolute_date": _absolute_date(item.published_at),
            "stars": _stars(item.importance),
            "tags": item.tags,
            "article_url": article_url,
            "is_internal_link": is_internal,
        }

    def _build_homepage_context(
        self,
        feed: Feed,
        allow_indexing: bool,
        item_slugs: dict[str, str],
        renderer: HtmlRenderer,
        day_iso: str,
    ) -> dict[str, Any]:
        items_by_id = {i.id: i for i in feed.items}
        y, m, d = day_iso.split("-")

        top10_cards: list[str] = []
        top10_itemlist: list[dict[str, str]] = []
        for idx, item_id in enumerate(feed.top10, start=1):
            item = items_by_id.get(item_id)
            if not item:
                continue
            card_ctx = self._build_card_ctx(item, day_iso, item_slugs)
            ctx = {**card_ctx, "order": idx}
            top10_cards.append(renderer.render_raw("partials/_card_top10.html.jinja", ctx))
            # ItemList schema: URL assoluta se articolo interno, altrimenti
            # puntiamo al snapshot del giorno (no URL esterne per non
            # inquinare il segnale di Google sui nostri URL)
            if card_ctx.get("is_internal_link"):
                item_url = canonical(card_ctx["article_url"])
            else:
                item_url = canonical(f"/archivio/{y}/{m}/{d}/")
            top10_itemlist.append({"url": item_url, "name": item.title_it})

        categories = []
        for cat_id, ids in feed.categories.items():
            cards = []
            for item_id in ids:
                item = items_by_id.get(item_id)
                if not item:
                    continue
                cards.append(
                    renderer.render_raw(
                        "partials/_card_category.html.jinja",
                        self._build_card_ctx(item, day_iso, item_slugs),
                    )
                )
            if cards:
                categories.append(
                    {
                        "label": _CATEGORY_LABELS.get(cat_id, cat_id),
                        "icon": _CATEGORY_ICONS.get(cat_id, "-"),
                        "path": make_category_path(cat_id),
                        "cards": cards,
                    }
                )

        meta_line = (
            f"SYSTEM STATUS: OPTIMAL // LAST REFRESH "
            f"{format_date_it(feed.generated_at_local, '%A %d %B %Y, %H:%M')} // "
            f"{feed.stats.sources_checked} SOURCES // {feed.stats.items_after_dedup} LOGS // "
            f"{feed.stats.doc_changes_detected} DOC CHANGES // €{feed.stats.ai_cost_eur:.3f} AI COST"
        )

        return {
            "page_title": "Notizie SEO di oggi: novità Google, AI e aggiornamenti",
            "page_description": (
                "Hub giornaliero di notizie SEO e AI aggiornato alle 07:00. "
                "Fonti autorevoli, riassunti in italiano, rilevamento modifiche policy Google."
            ),
            "canonical_url": canonical("/"),
            "active_nav": "today",
            "noindex": not allow_indexing,
            "meta_line": meta_line,
            "top10_cards": top10_cards,
            "top10_itemlist": top10_itemlist,
            "top10_itemlist_name": "Top 10 del giorno — Osservatorio SEO",
            "categories": categories,
            "failed_sources": [fs.model_dump() for fs in feed.failed_sources],
            "tracker_teaser": self._build_tracker_teaser(),
            "breadcrumbs": [{"name": "Home", "url": canonical("/")}],
        }

    def _ssg_homepage(
        self,
        renderer: HtmlRenderer,
        feed: Feed,
        site_dir: Path,
        allow_indexing: bool,
        item_slugs: dict[str, str],
        day_iso: str,
    ) -> None:
        context = self._build_homepage_context(feed, allow_indexing, item_slugs, renderer, day_iso)
        html = renderer.render_homepage(context)
        (site_dir / "index.html").write_text(html, encoding="utf-8")

    def _ssg_snapshot(
        self,
        renderer: HtmlRenderer,
        feed: Feed,
        site_dir: Path,
        allow_indexing: bool,
        item_slugs: dict[str, str],
        day_iso: str,
    ) -> None:
        base = self._build_homepage_context(feed, allow_indexing, item_slugs, renderer, day_iso)
        y, m, d = day_iso.split("-")
        # Mesi minuscoli: in italiano vanno cosi' nel testo corrente, anche
        # dentro un <title>. _MONTH_LABELS li ha capitalizzati perche' servono
        # anche da soli nei breadcrumb, dove la maiuscola e' corretta.
        day_label_full = format_date_it(datetime(int(y), int(m), int(d)), "%-d %B %Y").lower()
        ctx = {
            **base,
            "page_title": f"Notizie SEO del {day_label_full} — Osservatorio SEO",
            "page_description": (
                f"Le notizie SEO e AI del {day_label_full}: "
                f"{feed.stats.items_after_dedup} "
                f"{'segnalazione' if feed.stats.items_after_dedup == 1 else 'segnalazioni'} "
                "da fonti autorevoli, "
                "riassunte in italiano nell'archivio di Osservatorio SEO."
            ),
            "canonical_url": canonical(f"/archivio/{y}/{m}/{d}/"),
            "active_nav": "archive",
            "meta_line": f"SNAPSHOT {day_iso} // " + base["meta_line"],
            "top10_title": f"> TOP 10 DEL GIORNO {d} {m} {y}",
            "categories_title": f"> TUTTE PER CATEGORIA {d} {m} {y}",
            "breadcrumbs": [
                {"name": "Home", "url": canonical("/")},
                {"name": "Archivio", "url": canonical("/archivio/")},
                {"name": y, "url": canonical(f"/archivio/{y}/")},
                {
                    "name": _MONTH_LABELS[int(m)],
                    "url": canonical(f"/archivio/{y}/{m}/"),
                },
                {"name": day_iso, "url": canonical(f"/archivio/{y}/{m}/{d}/")},
            ],
        }
        html = renderer.render_snapshot(ctx)
        target = site_dir / "archivio" / y / m / d
        target.mkdir(parents=True, exist_ok=True)
        (target / "index.html").write_text(html, encoding="utf-8")

    def _ssg_articles(
        self,
        renderer: HtmlRenderer,
        feed: Feed,
        site_dir: Path,
        allow_indexing: bool,
        item_slugs: dict[str, str],
        day_iso: str,
    ) -> None:
        y, m, d = day_iso.split("-")

        # Mappa tag -> dossier: un tag cliccabile ha senso solo se porta a un
        # contenuto vero (il dossier che lo tratta), non a un hub generico
        # (i tag hub sono disattivati, vedi nota in _ssg_category_tag_hubs).
        tag_to_dossier = {p.tag: p.slug for p in self._load_pillars()}
        topic_guides: dict[str, dict[str, str]] = {}
        for topic in self._load_topics().values():
            for t in topic.tags:
                tag_to_dossier[t] = topic.slug
                topic_guides[t] = {"slug": topic.slug, "title": topic.title}

        # Pool per la sezione "Correlati": costruito una volta per tutto
        # l'archivio, poi filtrato per item in _related_articles().
        item_idx = self._build_item_index()

        for item in feed.items:
            if not is_indexable(item) or item.id not in item_slugs:
                continue
            slug = item_slugs[item.id]
            article_url = canonical(f"/archivio/{y}/{m}/{d}/{slug}/")
            # Una modifica del Doc Watcher ha la sua pagina in /modifiche/,
            # con il diff: e' quella la versione da indicizzare.
            doc_link = self._doc_change_links().get(item.id)
            canonical_url = canonical(doc_link) if doc_link else article_url
            related = _related_articles(item_idx, item.id, item.category, item.tags, day_iso)
            ctx = {
                "page_title": f"{item.title_it} — Osservatorio SEO",
                "page_description": _meta_description(item.summary_it),
                "canonical_url": canonical_url,
                "active_nav": "archive",
                "tag_to_dossier": tag_to_dossier,
                "topic_guide": next(
                    (topic_guides[t] for t in item.tags if t in topic_guides), None
                ),
                "related_articles": related,
                "noindex": not allow_indexing or not is_indexable(item),
                "og_type": "article",
                "item": item.model_dump(mode="json"),
                "stars": _stars(item.importance),
                "absolute_date": _absolute_date(item.published_at),
                "day_label": format_date_it(feed.generated_at_local, "%A %d %B %Y"),
                "day_path": f"/archivio/{y}/{m}/{d}/",
                "category_path": make_category_path(item.category),
                "category_label": _CATEGORY_LABELS.get(item.category, item.category),
                # Data di pubblicazione SUL SITO (questo run), non della
                # fonte: e' quella corretta per NewsArticle.datePublished.
                "published_iso": feed.generated_at.isoformat(),
                "article_url": article_url,
                "word_count": len((item.summary_it or "").split()),
                "breadcrumbs": [
                    {"name": "Home", "url": canonical("/"), "site_path": "/"},
                    {"name": "Archivio", "url": canonical("/archivio/"), "site_path": "/archivio/"},
                    {
                        "name": y,
                        "url": canonical(f"/archivio/{y}/"),
                        "site_path": f"/archivio/{y}/",
                    },
                    {
                        # Nome del mese, non "09": il breadcrumb e' testo per
                        # utenti e per la SERP, non un percorso di filesystem.
                        "name": _MONTH_LABELS[int(m)],
                        "url": canonical(f"/archivio/{y}/{m}/"),
                        "site_path": f"/archivio/{y}/{m}/",
                    },
                    {
                        "name": f"{int(d)} {_MONTH_LABELS[int(m)].lower()}",
                        "url": canonical(f"/archivio/{y}/{m}/{d}/"),
                        "site_path": f"/archivio/{y}/{m}/{d}/",
                    },
                    {"name": item.title_it, "url": article_url, "site_path": ""},
                ],
            }
            html = renderer.render_article(ctx)
            target = site_dir / "archivio" / y / m / d / slug
            target.mkdir(parents=True, exist_ok=True)
            (target / "index.html").write_text(html, encoding="utf-8")

    # --- Archive hubs + category/tag ---

    def _ssg_archive_hubs(
        self,
        renderer: HtmlRenderer,
        site_dir: Path,
        allow_indexing: bool,
    ) -> None:
        dated_files = sorted(
            (
                p
                for p in self._archive_dir.glob("*.json")
                if p.stem != "index" and re.match(r"^\d{4}-\d{2}-\d{2}$", p.stem)
            ),
            key=lambda p: p.stem,
            reverse=True,
        )
        if not dated_files:
            return

        by_year: dict[int, dict[int, list[str]]] = defaultdict(lambda: defaultdict(list))
        day_item_counts: dict[str, int] = {}
        for p in dated_files:
            try:
                y, m, d = p.stem.split("-")
                by_year[int(y)][int(m)].append(d)
            except ValueError:
                continue
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                day_item_counts[p.stem] = len(data.get("items", []))
            except Exception:  # noqa: BLE001
                day_item_counts[p.stem] = 0

        # Archive index
        years_ctx = [
            {
                "year": y,
                "path": f"/archivio/{y:04d}/",
                "count": sum(len(v) for v in months.values()),
            }
            for y, months in sorted(by_year.items(), reverse=True)
        ]
        idx_ctx = {
            "page_title": "Archivio — Osservatorio SEO",
            "page_description": "Tutte le giornate archiviate di Osservatorio SEO",
            "canonical_url": canonical("/archivio/"),
            "active_nav": "archive",
            "noindex": not allow_indexing,
            "meta_line": f"{len(dated_files)} LOG FILES",
            "years": years_ctx,
            "breadcrumbs": [
                {"name": "Home", "url": canonical("/")},
                {"name": "Archivio", "url": canonical("/archivio/")},
            ],
        }
        (site_dir / "archivio").mkdir(parents=True, exist_ok=True)
        (site_dir / "archivio" / "index.html").write_text(
            renderer.render_archive_index(idx_ctx), encoding="utf-8"
        )

        # Year hubs
        for year, months in by_year.items():
            y_ctx = {
                "page_title": f"Archivio {year} — Osservatorio SEO",
                "page_description": f"Archivio di tutte le notizie del {year}",
                "canonical_url": canonical(f"/archivio/{year:04d}/"),
                "active_nav": "archive",
                "noindex": not allow_indexing,
                "year": year,
                "months": [
                    {
                        "label": _MONTH_LABELS[month],
                        "path": f"/archivio/{year:04d}/{month:02d}/",
                        "count": len(days),
                    }
                    for month, days in sorted(months.items(), reverse=True)
                ],
                "breadcrumbs": [
                    {"name": "Home", "url": canonical("/")},
                    {"name": "Archivio", "url": canonical("/archivio/")},
                    {"name": str(year), "url": canonical(f"/archivio/{year:04d}/")},
                ],
            }
            y_dir = site_dir / "archivio" / f"{year:04d}"
            y_dir.mkdir(parents=True, exist_ok=True)
            (y_dir / "index.html").write_text(renderer.render_year_hub(y_ctx), encoding="utf-8")

            # Month hubs
            for month, days in months.items():
                m_ctx = {
                    "page_title": f"Archivio {_MONTH_LABELS[month]} {year} — Osservatorio SEO",
                    "page_description": f"Notizie SEO e AI di {_MONTH_LABELS[month]} {year}",
                    "canonical_url": canonical(f"/archivio/{year:04d}/{month:02d}/"),
                    "active_nav": "archive",
                    "noindex": not allow_indexing,
                    "year": year,
                    "year_path": f"/archivio/{year:04d}/",
                    "month_label": _MONTH_LABELS[month],
                    "days": [
                        {
                            "date": f"{year:04d}-{month:02d}-{day}",
                            "path": f"/archivio/{year:04d}/{month:02d}/{day}/",
                            "label": f"{int(day)} {_MONTH_LABELS[month]}",
                            "count": day_item_counts.get(f"{year:04d}-{month:02d}-{day}", 0),
                        }
                        for day in sorted(days, reverse=True)
                    ],
                    "breadcrumbs": [
                        {"name": "Home", "url": canonical("/")},
                        {"name": "Archivio", "url": canonical("/archivio/")},
                        {"name": str(year), "url": canonical(f"/archivio/{year:04d}/")},
                        {
                            "name": _MONTH_LABELS[month],
                            "url": canonical(f"/archivio/{year:04d}/{month:02d}/"),
                        },
                    ],
                }
                m_dir = y_dir / f"{month:02d}"
                m_dir.mkdir(parents=True, exist_ok=True)
                (m_dir / "index.html").write_text(
                    renderer.render_month_hub(m_ctx), encoding="utf-8"
                )

    def _ssg_category_tag_hubs(
        self,
        renderer: HtmlRenderer,
        feed: Feed,
        site_dir: Path,
        allow_indexing: bool,
        item_slugs: dict[str, str],
        day_iso: str,
    ) -> None:
        # Ultimi 30 giorni di archivio, non solo il feed di oggi: una hub
        # costruita sul solo giorno corrente sparisce (o resta vuota) per
        # qualunque categoria senza notizie proprio oggi, pur avendo storia
        # nell'archivio. Stesso pattern di dedup-per-URL di _ssg_top_week.
        cutoff = datetime.now(UTC) - timedelta(days=30)
        combined_items: list[Item] = []
        seen_urls: set[str] = set()
        # Giorno d'archivio di ogni item: serve come destinazione di ripiego
        # per le card degli item senza pagina propria (importance < 4). Senza,
        # il template le rende come <span> e restano testo non cliccabile.
        item_day: dict[str, str] = {}
        for item in feed.items:
            if item.url not in seen_urls:
                combined_items.append(item)
                seen_urls.add(item.url)
                item_day[item.id] = day_iso

        archive_files = sorted(
            (
                p
                for p in self._archive_dir.glob("*.json")
                if p.stem != "index" and p.stem != day_iso
            ),
            reverse=True,
        )
        for path in archive_files[:30]:
            try:
                past_feed = Feed.model_validate(json.loads(path.read_text(encoding="utf-8")))
            except Exception:  # noqa: BLE001
                continue
            if past_feed.generated_at < cutoff:
                continue
            for item in past_feed.items:
                if item.url in seen_urls:
                    continue
                combined_items.append(item)
                seen_urls.add(item.url)
                item_day[item.id] = path.stem

        combined_items.sort(key=lambda i: i.published_at, reverse=True)

        # Metadata (slug/site_path) degli item con pagina interna in QUALSIASI
        # giorno dell'archivio, non solo oggi: senza questo le card di un
        # item pubblicato ieri puntavano sempre all'URL esterno della fonte.
        item_idx = self._build_item_index()

        items_by_cat: dict[str, list[Item]] = defaultdict(list)
        items_by_tag: dict[str, list[Item]] = defaultdict(list)
        for item in combined_items:
            items_by_cat[item.category].append(item)
            for tag in item.tags:
                items_by_tag[tag].append(item)

        def build_teaser(item: Item) -> str:
            article_url, is_internal = _resolve_article_link(
                item, item_idx, item_slugs, day_iso, self._doc_change_links()
            )
            if not is_internal and item.id in item_day:
                # Nessuna pagina propria: si va allo snapshot del giorno in cui
                # la notizia e' comparsa. E' interno, pertinente, e da' un
                # percorso a chi arriva sulla hub di categoria (1.9-fix).
                dy, dm, dd = item_day[item.id].split("-")
                article_url = f"/archivio/{dy}/{dm}/{dd}/"
                is_internal = True
            return renderer.render_raw(
                "partials/_card_article_teaser.html.jinja",
                {
                    "item": item.model_dump(mode="json"),
                    "short_id": _short_id(item),
                    "relative_date": _relative_date(item.published_at),
                    "stars": _stars(item.importance),
                    "article_url": article_url,
                    "is_internal_link": is_internal,
                },
            )

        # Tutte le categorie note, non solo quelle con notizie negli ultimi
        # 30 giorni: altrimenti una categoria senza notizie perde la pagina
        # (e sparisce da sitemap/navigazione) invece di mostrarla vuota.
        for cat_id, label in _CATEGORY_LABELS.items():
            items = items_by_cat.get(cat_id, [])
            cards = [build_teaser(i) for i in items]
            ctx = {
                "page_title": _CATEGORY_PAGE_TITLES.get(cat_id, f"{label} — Osservatorio SEO"),
                "page_description": f"Notizie SEO e AI della categoria {label}, ultimi 30 giorni.",
                "canonical_url": canonical(make_category_path(cat_id)),
                "active_nav": "today",
                "noindex": not allow_indexing,
                "category_label": label,
                "meta_line": f"{len(items)} ARTICOLI (ULTIMI 30 GIORNI)",
                "teaser_cards": cards,
                "breadcrumbs": [
                    {"name": "Home", "url": canonical("/")},
                    {"name": label, "url": canonical(make_category_path(cat_id))},
                ],
            }
            target = site_dir / "categoria" / cat_id.replace("_", "-")
            target.mkdir(parents=True, exist_ok=True)
            (target / "index.html").write_text(renderer.render_category_hub(ctx), encoding="utf-8")

        # NOTE: le pagine /tag/<slug>/ sono intenzionalmente disabilitate.
        # I tag al momento non hanno una strategia SEO dedicata: la
        # generazione automatica produceva pagine thin-content duplicate
        # dei category hub e inquinava la sitemap. I tag restano come
        # metadata sugli item (card + article header) per raccogliere dati,
        # e nei template sono rese come <span> non cliccabili. Quando
        # avremo un vocabolario controllato (vedi tags.py) e abbastanza
        # data per costruire hub significativi, la generazione tag può
        # essere riattivata qui. `items_by_tag` resta calcolato sopra
        # per eventuale debug / stat, ma non è più usato per rendering.
        _ = items_by_tag  # silenzia linter, conservato per raccolta dati futura

    # --- Docs / About / SEO assets ---

    def _ssg_docs_and_about(
        self,
        renderer: HtmlRenderer,
        sources: list[Source],
        doc_pages: list[DocWatcherPage],
        site_dir: Path,
        allow_indexing: bool,
    ) -> None:
        enriched = []
        for s in sources:
            url = s.feed_url or s.target_url or ""
            enriched.append(
                {
                    "id": s.id,
                    "name": s.name,
                    "type": s.type,
                    "authority": s.authority,
                    "fetcher": s.fetcher,
                    "url": url,
                    "hostname": _safe_hostname(url),
                }
            )
        by_type: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for s in sorted(enriched, key=lambda x: -x["authority"]):
            by_type[_TYPE_LABELS.get(s["type"], s["type"].upper())].append(s)

        docs_ctx = {
            "page_title": "Docs — Osservatorio SEO",
            "page_description": "Come funziona Osservatorio SEO: fonti, pipeline, stack.",
            "canonical_url": canonical("/docs/"),
            "active_nav": "docs",
            "noindex": not allow_indexing,
            "sources": enriched,
            "sources_by_type": dict(by_type),
            "doc_watcher_pages": [
                {
                    "id": p.id,
                    "name": p.name,
                    "url": p.url,
                    "type": p.type,
                    "importance": p.importance,
                    "hostname": _safe_hostname(p.url),
                }
                for p in sorted(doc_pages, key=lambda p: -p.importance)
            ],
            "breadcrumbs": [
                {"name": "Home", "url": canonical("/")},
                {"name": "Docs", "url": canonical("/docs/")},
            ],
        }
        (site_dir / "docs").mkdir(parents=True, exist_ok=True)
        (site_dir / "docs" / "index.html").write_text(
            renderer.render_docs(docs_ctx), encoding="utf-8"
        )

        about_ctx = {
            "page_title": "Chi siamo — Osservatorio SEO",
            "page_description": "Chi c'è dietro Osservatorio SEO",
            "canonical_url": canonical("/about/"),
            "active_nav": "",
            "noindex": not allow_indexing,
            "source_count": len(sources),
            "breadcrumbs": [
                {"name": "Home", "url": canonical("/")},
                {"name": "Chi siamo", "url": canonical("/about/")},
            ],
        }
        (site_dir / "about").mkdir(parents=True, exist_ok=True)
        (site_dir / "about" / "index.html").write_text(
            renderer.render_about(about_ctx), encoding="utf-8"
        )

    # --- Dossier pillar pages ---

    def _load_pillars(self) -> list[Pillar]:
        """Carica tutti i Pillar da ``data/pillars/*.json``."""
        pillars_dir = self._data_dir / "pillars"
        if not pillars_dir.exists():
            return []
        pillars: list[Pillar] = []
        for path in sorted(pillars_dir.glob("*.json")):
            try:
                pillar = Pillar.model_validate(json.loads(path.read_text(encoding="utf-8")))
                pillars.append(pillar)
            except Exception:  # noqa: BLE001
                continue
        return pillars

    def _build_item_index(self) -> dict[str, dict[str, Any]]:
        """Scansione una tantum di tutti gli archive per id → metadata dell'item.

        Ritorna mapping ``item.id → {date, title, source, importance, category,
        slug, site_path, url}`` per risolvere i ``Pillar.item_refs`` nel
        template, per il dedup cross-day (D 1.4: non generare una seconda
        pagina per un URL gia' pubblicato in un giorno precedente) e per la
        sezione "Correlati" nella pagina articolo.
        """
        idx: dict[str, dict[str, Any]] = {}
        # Ordine cronologico: serve a "seen_urls" per sapere qual e' il PRIMO
        # giorno in cui un URL ha ricevuto una pagina (stessa regola di
        # publish_ssg: niente seconda pagina per un URL gia' pubblicato).
        archive_files = sorted(
            (p for p in self._archive_dir.glob("*.json") if p.stem != "index"),
            key=lambda p: p.stem,
        )
        seen_urls: set[str] = set()
        for arc in archive_files:
            try:
                feed = Feed.model_validate(json.loads(arc.read_text(encoding="utf-8")))
            except Exception:  # noqa: BLE001
                continue
            day = arc.stem  # YYYY-MM-DD
            y, m, d = day.split("-")
            existing_slugs: set[str] = set()
            for item in feed.items:
                if not is_indexable(item) or item.url in seen_urls:
                    continue
                slug = make_unique_slug(item.title_it, existing_slugs)
                existing_slugs.add(slug)
                site_path = f"/archivio/{y}/{m}/{d}/{slug}/"
                idx[item.id] = {
                    "date": day,
                    "title": item.title_it,
                    "source": item.source.name,
                    "importance": item.importance,
                    "category": item.category,
                    "tags": item.tags,
                    "stars": _stars(item.importance),
                    "site_path": site_path,
                    "url": item.url,
                }
                seen_urls.add(item.url)
        return idx

    def _ssg_dossiers(
        self,
        renderer: HtmlRenderer,
        site_dir: Path,
        allow_indexing: bool,
    ) -> None:
        pillars = self._load_pillars()
        topics = self._load_topics()
        if not pillars and not topics:
            return
        item_idx = self._build_item_index()
        # Una pagina sul tema prende il posto del dossier AI con lo stesso slug.
        pillars = [p for p in pillars if p.slug not in topics]

        # Index page /dossier/
        index_entries = []
        for p in pillars:
            word_count = len(
                (p.intro_long + " " + p.context_section + " " + p.timeline_narrative).split()
            )
            index_entries.append(
                {
                    "tag": p.tag,
                    "slug": p.slug,
                    "title_it": p.title_it,
                    "subtitle_it": p.subtitle_it,
                    "refs_count": len(p.item_refs),
                    "updated_label": format_date_it(p.generated_at, "%d %B %Y"),
                    "word_count": word_count,
                }
            )
        topic_ctxs = {
            slug: self._topic_ctx(topic, item_idx, allow_indexing) for slug, topic in topics.items()
        }
        for slug, tctx in topic_ctxs.items():
            index_entries.insert(
                0,
                {
                    "tag": topics[slug].tags[0],
                    "slug": slug,
                    "title_it": topics[slug].title,
                    "subtitle_it": topics[slug].description,
                    "refs_count": tctx["events_count"],
                    "updated_label": tctx["updated_label"],
                    "word_count": tctx["word_count"],
                },
            )
        index_target = site_dir / "dossier"
        index_target.mkdir(parents=True, exist_ok=True)
        index_ctx = {
            "page_title": "Dossier SEO — Osservatorio SEO",
            "page_description": (
                "Approfondimenti editoriali su core update, E-E-A-T, Googlebot e "
                "altri temi SEO critici. Sintesi analitiche con articoli di riferimento, "
                "takeaways operativi e prospettive future."
            ),
            "canonical_url": canonical("/dossier/"),
            "active_nav": "dossier",
            "noindex": not allow_indexing,
            "pillars": index_entries,
            "breadcrumbs": [
                {"name": "Home", "url": canonical("/")},
                {"name": "Dossier", "url": canonical("/dossier/")},
            ],
        }
        (index_target / "index.html").write_text(
            renderer.render_dossier_index(index_ctx), encoding="utf-8"
        )

        for pillar in pillars:
            slug_dir = pillar.slug
            target = site_dir / "dossier" / slug_dir
            target.mkdir(parents=True, exist_ok=True)

            related: list[dict[str, Any]] = []
            for iid in pillar.item_refs:
                meta = item_idx.get(iid)
                if meta is None:
                    continue
                related.append(meta)
            # Ordine cronologico discendente (più recenti prima) per UX
            related.sort(key=lambda r: r["date"], reverse=True)

            updated_iso = pillar.generated_at.isoformat()
            updated_label = format_date_it(pillar.generated_at, "%d %B %Y")
            article_url = canonical(f"/dossier/{slug_dir}/")

            ctx = {
                # pillar.title_it e' gia' completo di branding (il prompt lo
                # genera nella forma "<Tema>: il dossier di Osservatorio SEO"):
                # appendere un altro suffisso qui produceva un doppio brand
                # nel <title> (D10), es. "... di Osservatorio SEO — Dossier
                # Osservatorio SEO".
                "page_title": pillar.title_it,
                "page_description": pillar.subtitle_it,
                "canonical_url": article_url,
                "active_nav": "dossier",
                "noindex": not allow_indexing,
                "og_type": "article",
                "pillar": pillar.model_dump(mode="json"),
                "related_articles": related,
                "updated_iso": updated_iso,
                "updated_label": updated_label,
                "article_url": article_url,
                "breadcrumbs": [
                    {"name": "Home", "url": canonical("/"), "site_path": "/"},
                    {
                        "name": "Dossier",
                        "url": canonical("/dossier/"),
                        "site_path": "/dossier/",
                    },
                    {
                        "name": pillar.title_it,
                        "url": article_url,
                        "site_path": "",
                    },
                ],
            }
            html = renderer.render_dossier(ctx)
            (target / "index.html").write_text(html, encoding="utf-8")

        reviews = []
        for slug, tctx in topic_ctxs.items():
            target = site_dir / "dossier" / slug
            target.mkdir(parents=True, exist_ok=True)
            (target / "index.html").write_text(renderer.render_topic(tctx), encoding="utf-8")
            rv = tp.review_needed(topics[slug], item_idx, self._doc_change_records())
            if rv:
                reviews.append(rv)
        self._write_topic_reviews(reviews)

    # --- Pagine sui temi ---

    def _load_topics(self) -> dict[str, tp.Topic]:
        return tp.load_topics(self._topics_dir)

    def _write_topic_reviews(self, reviews: list[dict[str, Any]]) -> None:
        """Scrive (o svuota) l'elenco delle guide da rileggere, letto dal workflow."""
        out = self._data_dir / "state" / "temi" / tp.REVIEW_FILE
        if not reviews and not out.exists():
            return
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(reviews, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def _topic_ctx(
        self,
        topic: tp.Topic,
        item_idx: dict[str, dict[str, Any]],
        allow_indexing: bool,
    ) -> dict[str, Any]:
        html, toc = tp.render_body(topic.body_md)
        months = tp.timeline(topic, item_idx)
        for m in months:
            y, mo = m["month"].split("-")
            m["label"] = format_date_it(datetime(int(y), int(mo), 1), "%B %Y")
        doc_records = [r for r in self._doc_change_records() if r.page_id in topic.doc_watcher]
        doc_changes = [
            {
                "day": r.day,
                "day_label": _day_label(r.day),
                "title": _doc_change_title(r),
                "page_name": r.page_name,
                "path": r.path,
            }
            for r in doc_records[:8]
        ]
        watched = [
            {"name": self._doc_page_names.get(pid, (pid, ""))[0], "path": dc.doc_path(pid)}
            for pid in topic.doc_watcher
        ]
        patents = [
            {
                "slug": p.slug,
                "number": p.doc.number,
                "title_it": p.analysis.title_it if p.analysis else p.doc.title,
                "date": p.doc.publication_date.isoformat() if p.doc.publication_date else "",
            }
            for p in tp.select_patents(topic, self._load_patents())
        ]
        last_dates = [topic.reviewed.isoformat()]
        if months:
            last_dates.append(months[0]["events"][0]["date"])
        if doc_records:
            last_dates.append(doc_records[0].day)
        updated = max(last_dates)
        article_url = canonical(f"/dossier/{topic.slug}/")
        return {
            "page_title": topic.page_title,
            "page_description": topic.description,
            "canonical_url": article_url,
            "article_url": article_url,
            "active_nav": "dossier",
            "noindex": not allow_indexing,
            "og_type": "article",
            "topic": topic,
            "parts": tp.split_dynamic(html),
            "toc": toc,
            "numbers": topic.numbers,
            "months": months,
            "events_count": sum(len(m["events"]) for m in months),
            "doc_changes": doc_changes,
            "watched_docs": watched,
            "patents": patents,
            "faq": tp.extract_faq(topic.body_md),
            "word_count": tp.word_count(topic.body_md),
            "reviewed_label": format_date_it(
                datetime.combine(topic.reviewed, datetime.min.time()), "%d %B %Y"
            ),
            "reviewed_iso": topic.reviewed.isoformat(),
            "updated_iso": updated,
            "updated_label": _day_label(updated),
            "breadcrumbs": [
                {"name": "Home", "url": canonical("/"), "site_path": "/"},
                {"name": "Dossier", "url": canonical("/dossier/"), "site_path": "/dossier/"},
                {"name": topic.title, "url": article_url, "site_path": ""},
            ],
        }

    # --- Brevetti ---

    def _load_patents(self) -> list[Patent]:
        """Carica le schede da ``data/patents/*.json``, piu' recenti prima."""
        patents_dir = self._data_dir / "patents"
        if not patents_dir.exists():
            return []
        patents: list[Patent] = []
        for path in sorted(patents_dir.glob("*.json")):
            try:
                patents.append(Patent.model_validate_json(path.read_text(encoding="utf-8")))
            except Exception:  # noqa: BLE001
                continue
        patents.sort(key=lambda p: p.doc.publication_date or datetime.min.date(), reverse=True)
        return patents

    def _ssg_patents(
        self,
        renderer: HtmlRenderer,
        site_dir: Path,
        allow_indexing: bool,
    ) -> None:
        patents = self._load_patents()
        target_root = site_dir / "brevetti"
        # Come per l'archivio: una scheda rimossa da data/patents non deve
        # restare online come pagina orfana.
        shutil.rmtree(target_root, ignore_errors=True)
        if not patents:
            return
        by_number = {p.doc.number: p for p in patents}

        rows = [
            {
                "slug": p.slug,
                "number": p.doc.number,
                "year": p.doc.publication_date.year if p.doc.publication_date else "",
                "title_it": p.analysis.title_it,
                "theme": p.analysis.theme,
                "theme_label": THEMES.get(p.analysis.theme, p.analysis.theme),
                "stars": _stars(p.analysis.seo_relevance),
                "is_grant": p.doc.is_grant,
            }
            for p in patents
        ]
        theme_counts: dict[str, int] = defaultdict(int)
        for r in rows:
            theme_counts[r["theme"]] += 1
        themes = [
            {"key": k, "label": label, "count": theme_counts[k]}
            for k, label in THEMES.items()
            if theme_counts.get(k)
        ]

        index_url = canonical("/brevetti/")
        target_root.mkdir(parents=True, exist_ok=True)
        index_ctx = {
            "page_title": "Brevetti Google per la SEO — Osservatorio SEO",
            "page_description": (
                "I brevetti di Google che contano per la SEO, letti dal testo originale: "
                "cosa rivendicano, cosa potrebbero significare e cosa non dimostrano."
            ),
            "canonical_url": index_url,
            "active_nav": "brevetti",
            "noindex": not allow_indexing,
            "rows": rows,
            "themes": themes,
            "breadcrumbs": [
                {"name": "Home", "url": canonical("/")},
                {"name": "Brevetti", "url": index_url},
            ],
        }
        (target_root / "index.html").write_text(
            renderer.render_patents_index(index_ctx), encoding="utf-8"
        )

        for patent in patents:
            doc = patent.doc
            # Parenti gia' schedati: link interno; gli altri vanno a Google Patents.
            # La relazione si guarda da entrambi i lati, perche' la pagina della
            # continuation non sempre elenca l'originale come "parent".
            family = []
            for member in doc.family:
                family.append(
                    {
                        "number": member.number,
                        "relation": member.relation,
                        "direction": member.direction,
                        "internal": member.number in by_number,
                        "slug": member.number.lower(),
                        "title_it": by_number[member.number].analysis.title_it
                        if member.number in by_number
                        else member.title,
                    }
                )
            listed = {f["number"] for f in family}
            for other in patents:
                if other.doc.number in listed or other is patent:
                    continue
                if any(m.number == doc.number for m in other.doc.family):
                    family.append(
                        {
                            "number": other.doc.number,
                            "relation": None,
                            "direction": "priority",
                            "internal": True,
                            "slug": other.slug,
                            "title_it": other.analysis.title_it,
                        }
                    )
            # Prima le schede interne, poi le relazioni dichiarate (Continuation,
            # Division...), poi le altre: alcune famiglie storiche superano le
            # 40 pubblicazioni e una lista cosi' non serve a nessuno.
            family.sort(key=lambda f: (not f["internal"], f["relation"] is None, f["number"]))
            family_more = max(0, len(family) - FAMILY_MAX_ROWS)
            family = family[:FAMILY_MAX_ROWS]

            page_url = canonical(f"/brevetti/{patent.slug}/")
            target = target_root / patent.slug
            target.mkdir(parents=True, exist_ok=True)
            ctx = {
                "page_title": f"{doc.number}: {patent.analysis.title_it} — Brevetti Google",
                "page_description": patent.analysis.summary[:300],
                "canonical_url": page_url,
                "active_nav": "brevetti",
                "noindex": not allow_indexing,
                "og_type": "article",
                "patent": patent.model_dump(mode="json"),
                "is_grant": doc.is_grant,
                "google_patents_url": doc.url,
                "theme_label": THEMES.get(patent.analysis.theme, patent.analysis.theme),
                "stars": _stars(patent.analysis.seo_relevance),
                "family": family,
                "family_more": family_more,
                "publication_label": format_date_it(
                    datetime.combine(doc.publication_date, datetime.min.time()), "%d %B %Y"
                )
                if doc.publication_date
                else None,
                "updated_iso": patent.generated_at.isoformat(),
                "updated_label": format_date_it(patent.generated_at, "%d %B %Y"),
                "article_url": page_url,
                "breadcrumbs": [
                    {"name": "Home", "url": canonical("/"), "site_path": "/"},
                    {"name": "Brevetti", "url": index_url, "site_path": "/brevetti/"},
                    {"name": doc.number, "url": page_url, "site_path": ""},
                ],
            }
            (target / "index.html").write_text(renderer.render_patent(ctx), encoding="utf-8")

    # --- Modifiche del Doc Watcher (/modifiche/) ---

    def _set_doc_pages(self, doc_pages: list[DocWatcherPage]) -> None:
        self._doc_page_importance = {p.id: p.importance for p in doc_pages}
        names = {p.id: (p.name, p.url) for p in doc_pages}
        if names != self._doc_page_names:
            self._doc_page_names = names
            self._doc_change_cache = None

    def _doc_change_records(self) -> list[dc.DocChangeRecord]:
        """Storico delle modifiche (diff salvati + item d'archivio), letto una volta."""
        if self._doc_change_cache is None:
            self._doc_change_cache = dc.load_doc_changes(
                self._data_dir / "state" / "doc_watcher",
                self._archive_dir,
                self._doc_page_names,
            )
        return self._doc_change_cache

    def _doc_change_links(self) -> dict[str, str]:
        return dc.doc_change_links(self._doc_change_records())

    def _ssg_doc_changes(
        self,
        renderer: HtmlRenderer,
        doc_pages: list[DocWatcherPage],
        site_dir: Path,
        allow_indexing: bool,
    ) -> None:
        records = self._doc_change_records()
        target_root = site_dir / dc.BASE_PATH.strip("/")
        # Rigenerata per intero a ogni run: una modifica rimossa dallo state
        # non deve restare online come pagina orfana.
        shutil.rmtree(target_root, ignore_errors=True)
        target_root.mkdir(parents=True, exist_ok=True)

        index_url = canonical(dc.BASE_PATH)
        importance_by_page = {p.id: p.importance for p in doc_pages}
        by_page: dict[str, list[dc.DocChangeRecord]] = defaultdict(list)
        for r in records:
            by_page[r.page_id].append(r)

        def row(r: dc.DocChangeRecord) -> dict[str, Any]:
            return {
                "path": r.path,
                "day": r.day,
                "day_label": _day_label(r.day),
                "page_name": r.page_name,
                "doc_path": dc.doc_path(r.page_id),
                "title": _doc_change_title(r),
                "stars": _stars(r.item.importance) if r.item else "",
                "lines_added": r.lines_added,
                "lines_removed": r.lines_removed,
            }

        # Documenti: prima quelli sorvegliati oggi (in ordine di importanza),
        # poi quelli non piu' in config ma con uno storico.
        docs: list[dict[str, Any]] = []
        seen: set[str] = set()
        for p in sorted(doc_pages, key=lambda p: -p.importance):
            changes = by_page.get(p.id, [])
            docs.append(
                {
                    "id": p.id,
                    "name": p.name,
                    "url": p.url,
                    "hostname": _safe_hostname(p.url),
                    "path": dc.doc_path(p.id) if changes else None,
                    "count": len(changes),
                    "last_label": _day_label(changes[0].day) if changes else None,
                }
            )
            seen.add(p.id)
        for page_id, changes in by_page.items():
            if page_id in seen:
                continue
            docs.append(
                {
                    "id": page_id,
                    "name": changes[0].page_name,
                    "url": changes[0].page_url,
                    "hostname": _safe_hostname(changes[0].page_url),
                    "path": dc.doc_path(page_id),
                    "count": len(changes),
                    "last_label": _day_label(changes[0].day),
                }
            )

        index_ctx = {
            "page_title": "Modifiche alla documentazione Google — Osservatorio SEO",
            "page_description": (
                "Ogni modifica rilevata alle pagine ufficiali di Google Search e alle policy "
                "dei servizi AI, con il prima e dopo evidenziato e un riassunto in italiano."
            ),
            "canonical_url": index_url,
            "active_nav": "modifiche",
            "noindex": not allow_indexing,
            "rows": [row(r) for r in records],
            "docs": docs,
            "breadcrumbs": [
                {"name": "Home", "url": canonical("/")},
                {"name": "Modifiche", "url": index_url},
            ],
        }
        (target_root / "index.html").write_text(
            renderer.render_doc_changes_index(index_ctx), encoding="utf-8"
        )

        for page_id, changes in by_page.items():
            first = changes[0]
            doc_url = canonical(dc.doc_path(page_id))
            doc_dir = target_root / dc.doc_slug(page_id)
            doc_dir.mkdir(parents=True, exist_ok=True)
            doc_ctx = {
                "page_title": f"{first.page_name}: storico delle modifiche — Osservatorio SEO",
                "page_description": _meta_description(
                    f"Tutte le modifiche rilevate a {first.page_name} ({len(changes)}), "
                    "con data, riassunto in italiano e confronto prima/dopo."
                ),
                "canonical_url": doc_url,
                "active_nav": "modifiche",
                "noindex": not allow_indexing,
                "page_name": first.page_name,
                "page_url": first.page_url,
                "hostname": _safe_hostname(first.page_url),
                "importance": importance_by_page.get(page_id),
                "watched": page_id in importance_by_page,
                "rows": [row(r) for r in changes],
                "breadcrumbs": [
                    {"name": "Home", "url": canonical("/")},
                    {"name": "Modifiche", "url": index_url},
                    {"name": first.page_name, "url": doc_url},
                ],
            }
            (doc_dir / "index.html").write_text(
                renderer.render_doc_changes_doc(doc_ctx), encoding="utf-8"
            )

            for i, r in enumerate(changes):
                newer = changes[i - 1] if i > 0 else None
                older = changes[i + 1] if i + 1 < len(changes) else None
                mode = dc.display_mode(r.page_url)
                rendered = dc.render_diff(r.diff, mode)
                page_url = canonical(r.path)
                title = _doc_change_title(r)
                summary = r.item.summary_it if r.item else ""
                ctx = {
                    "page_title": f"{title} — Modifiche Osservatorio SEO",
                    "page_description": _meta_description(
                        summary or f"Modifica rilevata a {r.page_name} il {_day_label(r.day)}."
                    ),
                    "canonical_url": page_url,
                    "active_nav": "modifiche",
                    "noindex": not allow_indexing,
                    "og_type": "article",
                    "title": title,
                    "summary": summary,
                    "tags": r.item.tags if r.item else [],
                    "stars": _stars(r.item.importance) if r.item else "",
                    "page_name": r.page_name,
                    "page_url": r.page_url,
                    "hostname": _safe_hostname(r.page_url),
                    "doc_path": dc.doc_path(page_id),
                    "day_label": _day_label(r.day),
                    "day_iso": r.day,
                    "day_path": "/archivio/{}/{}/{}/".format(*r.day.split("-")),
                    "lines_added": r.lines_added,
                    "lines_removed": r.lines_removed,
                    "diff": rendered,
                    "wayback_url": f"https://web.archive.org/web/*/{r.page_url}"
                    if r.page_url
                    else None,
                    "newer": row(newer) if newer else None,
                    "older": row(older) if older else None,
                    "article_url": page_url,
                    "breadcrumbs": [
                        {"name": "Home", "url": canonical("/")},
                        {"name": "Modifiche", "url": index_url},
                        {"name": r.page_name, "url": doc_url},
                        {"name": _day_label(r.day), "url": page_url},
                    ],
                }
                target = doc_dir / r.day
                target.mkdir(parents=True, exist_ok=True)
                (target / "index.html").write_text(
                    renderer.render_doc_change(ctx), encoding="utf-8"
                )

    # --- Tracker dashboard ---

    def _ssg_tracker(
        self,
        renderer: HtmlRenderer,
        site_dir: Path,
        allow_indexing: bool,
    ) -> None:
        """Render /tracker/ (ultimo snapshot) e /tracker/YYYY-MM/ (archivio mensile, D11)."""
        monthly = self._load_tracker_snapshots_by_month()
        if not monthly:
            return

        latest_key = max(monthly.keys())
        latest = monthly[latest_key]

        archive_links = [
            {
                "label": format_date_it(datetime(y, m, 1), "%B %Y"),
                "path": f"/tracker/{y:04d}-{m:02d}/",
            }
            for (y, m) in sorted(monthly.keys(), reverse=True)
        ]

        self._render_tracker_page(
            renderer,
            latest,
            site_dir / "tracker",
            canonical_path="/tracker/",
            allow_indexing=allow_indexing,
            page_title="AI Tracker — Adozione e tendenze — Osservatorio SEO",
            page_description=(
                "Dashboard settimanale: quali AI usano gli italiani (Google Trends), "
                "traffico bot AI, crawler per settore, confronto Italia vs Mondo."
            ),
            breadcrumbs=[
                {"name": "Home", "url": canonical("/")},
                {"name": "Tracker", "url": canonical("/tracker/")},
            ],
            archive_links=archive_links,
        )

        for (y, m), snap in monthly.items():
            month_str = f"{y:04d}-{m:02d}"
            month_label = format_date_it(datetime(y, m, 1), "%B %Y")
            canonical_path = f"/tracker/{month_str}/"
            self._render_tracker_page(
                renderer,
                snap,
                site_dir / "tracker" / month_str,
                canonical_path=canonical_path,
                allow_indexing=allow_indexing,
                page_title=f"AI Tracker — {month_label} — Osservatorio SEO",
                page_description=(
                    f"Snapshot storico del tracker AI di {month_label}: adozione AI "
                    "in Italia, traffico bot, confronto con il mondo."
                ),
                breadcrumbs=[
                    {"name": "Home", "url": canonical("/")},
                    {"name": "Tracker", "url": canonical("/tracker/")},
                    {"name": month_label, "url": canonical(canonical_path)},
                ],
                archive_links=archive_links,
            )

    def _load_tracker_snapshots_by_month(self) -> dict[tuple[int, int], Any]:
        """Un TrackerSnapshot per mese: l'ultimo generato in quel mese.

        Usato sia per /tracker/YYYY-MM/ (D11) sia per la sitemap: cosi' un
        mese passato resta raggiungibile invece di sparire quando /tracker/
        passa all'ultimo snapshot piu' recente.
        """
        from osservatorio_seo.tracker.models import TrackerSnapshot

        snapshots_dir = self._data_dir / "tracker" / "snapshots"
        if not snapshots_dir.exists():
            return {}

        monthly: dict[tuple[int, int], TrackerSnapshot] = {}
        for path in sorted(snapshots_dir.glob("*.json")):
            try:
                snap = TrackerSnapshot.model_validate_json(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if snap.schema_version not in ("2.0", "3.0"):
                continue
            key = (snap.generated_at.year, snap.generated_at.month)
            existing = monthly.get(key)
            if existing is None or snap.generated_at > existing.generated_at:
                monthly[key] = snap
        return monthly

    def _render_tracker_page(
        self,
        renderer: HtmlRenderer,
        snapshot: Any,
        target_dir: Path,
        *,
        canonical_path: str,
        allow_indexing: bool,
        page_title: str,
        page_description: str,
        breadcrumbs: list[dict[str, str]],
        archive_links: list[dict[str, str]],
    ) -> None:
        updated_label = format_date_it(snapshot.generated_at, "%d %B %Y")
        nxt = snapshot.generated_at + timedelta(days=7)
        next_update = format_date_it(nxt, "%d %B %Y")

        ctx = {
            "page_title": page_title,
            "page_description": page_description,
            "canonical_url": canonical(canonical_path),
            "active_nav": "tracker",
            "noindex": not allow_indexing,
            "og_type": "website",
            "page_headline": f"AI Tracker — Settimana {snapshot.week}, {snapshot.year}",
            "updated_label": updated_label,
            "updated_iso": snapshot.generated_at.isoformat(),
            "next_update_label": next_update,
            "tracker_json": snapshot.model_dump_json(),
            # D11: numeri reali in tabella HTML, non solo dentro il canvas
            # JS (invisibili a crawler e client senza JS).
            "trends_table": _build_tracker_trends_table(snapshot),
            # D11: se la tabella e' vuota, mostriamo il vero errore di
            # DataForSEO invece di una sezione silenziosamente vuota.
            "trends_warning": _tracker_trends_warning(snapshot),
            # D11: partial mai incluso finora.
            "dataset_name": "Osservatorio SEO — AI Tracker",
            "dataset_description": page_description,
            "dataset_url": canonical(canonical_path),
            "csv_path": canonical_path + "data.csv",
            "archive_links": archive_links,
            "breadcrumbs": breadcrumbs,
        }

        target_dir.mkdir(parents=True, exist_ok=True)
        (target_dir / "index.html").write_text(renderer.render_tracker(ctx), encoding="utf-8")
        _write_tracker_csv(snapshot, target_dir / "data.csv")

    @staticmethod
    def _find_latest_snapshot(snapshots_dir: Path) -> Path | None:
        candidates = sorted(snapshots_dir.glob("*-W*.json"))
        return candidates[-1] if candidates else None

    def _build_tracker_teaser(self) -> dict[str, Any] | None:
        """Produce a small dict for homepage tracker teaser, or None."""
        from osservatorio_seo.tracker.models import TrackerSnapshot

        snapshots_dir = self._data_dir / "tracker" / "snapshots"
        if not snapshots_dir.exists():
            return None
        latest = self._find_latest_snapshot(snapshots_dir)
        if latest is None:
            return None
        try:
            snapshot = TrackerSnapshot.model_validate_json(latest.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return None

        if snapshot.schema_version not in ("2.0", "3.0"):
            return None

        # AI top 3 from Google Trends averages (IT)
        ai_top3: list[dict[str, Any]] = []
        if snapshot.trends_it.averages:
            ranked = sorted(snapshot.trends_it.averages.items(), key=lambda x: x[1], reverse=True)
            for name, avg in ranked[:3]:
                ai_top3.append({"name": name, "avg": avg})

        # Bot percentage
        bot_pct = None
        if snapshot.bot_human_it.points:
            bot_pct = snapshot.bot_human_it.points[-1].bot_pct

        # Latest trends values
        trends_latest: dict[str, int] = {}
        if snapshot.trends_it.points:
            trends_latest = snapshot.trends_it.points[-1].values

        return {
            "ai_top3": ai_top3,
            "bot_pct_it": bot_pct,
            "trends_latest": trends_latest,
            "week": snapshot.week,
            "year": snapshot.year,
        }

    def _ssg_seo_assets(
        self,
        renderer: HtmlRenderer,
        feed: Feed,
        site_dir: Path,
        allow_indexing: bool,
        item_slugs: dict[str, str],
        day_iso: str,
    ) -> None:
        y, m, d = day_iso.split("-")
        today = day_iso

        urls: list[dict[str, Any]] = [
            {"loc": canonical("/"), "lastmod": today, "priority": "1.0", "changefreq": "daily"},
            {
                "loc": canonical("/top-settimana/"),
                "lastmod": today,
                "priority": "0.9",
                "changefreq": "daily",
            },
            {
                "loc": canonical("/archivio/"),
                "lastmod": today,
                "priority": "0.7",
                "changefreq": "daily",
            },
            {
                "loc": canonical("/docs/"),
                "lastmod": today,
                "priority": "0.3",
                "changefreq": "monthly",
            },
            {
                "loc": canonical("/about/"),
                "lastmod": today,
                "priority": "0.3",
                "changefreq": "monthly",
            },
        ]

        # Tracker: add if snapshots exist
        tracker_snapshots = self._data_dir / "tracker" / "snapshots"
        if tracker_snapshots.exists() and self._find_latest_snapshot(tracker_snapshots):
            urls.append(
                {
                    "loc": canonical("/tracker/"),
                    "lastmod": today,
                    "priority": "0.9",
                    "changefreq": "weekly",
                }
            )
            # D11: permalink mensili /tracker/YYYY-MM/, mai in sitemap prima.
            for (y, m), snap in self._load_tracker_snapshots_by_month().items():
                urls.append(
                    {
                        "loc": canonical(f"/tracker/{y:04d}-{m:02d}/"),
                        "lastmod": snap.generated_at.strftime("%Y-%m-%d"),
                        "priority": "0.5",
                        "changefreq": "monthly",
                    }
                )

        categories_seen = {i.category for i in feed.items}
        for cat in categories_seen:
            urls.append(
                {"loc": canonical(make_category_path(cat)), "lastmod": today, "priority": "0.6"}
            )
        # Tag pages intentionally NOT in sitemap — no SEO strategy on tags yet.

        # Snapshot giornalieri: un URL per ogni giorno archiviato (non solo
        # oggi), con lastmod = il giorno stesso: la pagina non cambia piu'
        # dopo la pubblicazione.
        for entry in self._build_archive_index():
            snap_y, snap_m, snap_d = entry["date"].split("-")
            urls.append(
                {
                    "loc": canonical(f"/archivio/{snap_y}/{snap_m}/{snap_d}/"),
                    "lastmod": entry["date"],
                    "priority": "0.8" if entry["date"] == today else "0.5",
                }
            )

        # Articoli: uno per ogni item indicizzabile mai pubblicato (da
        # _build_item_index, che scansiona tutto l'archivio), con lastmod
        # pari al giorno di pubblicazione sul sito — non "oggi" per tutti.
        for meta in self._build_item_index().values():
            urls.append(
                {"loc": canonical(meta["site_path"]), "lastmod": meta["date"], "priority": "0.7"}
            )

        # Dossier pillar pages: priorità alta perché sono contenuto evergreen
        for pillar in self._load_pillars():
            urls.append(
                {
                    "loc": canonical(f"/dossier/{pillar.slug}/"),
                    "lastmod": pillar.generated_at.strftime("%Y-%m-%d"),
                    "priority": "0.9",
                    "changefreq": "weekly",
                }
            )

        patents = self._load_patents()
        if patents:
            urls.append(
                {
                    "loc": canonical("/brevetti/"),
                    "lastmod": max(p.generated_at for p in patents).strftime("%Y-%m-%d"),
                    "priority": "0.8",
                    "changefreq": "weekly",
                }
            )
        for patent in patents:
            urls.append(
                {
                    "loc": canonical(f"/brevetti/{patent.slug}/"),
                    "lastmod": patent.generated_at.strftime("%Y-%m-%d"),
                    "priority": "0.7",
                    "changefreq": "monthly",
                }
            )

        doc_records = self._doc_change_records()
        if doc_records:
            urls.append(
                {
                    "loc": canonical(dc.BASE_PATH),
                    "lastmod": doc_records[0].day,
                    "priority": "0.8",
                    "changefreq": "daily",
                }
            )
            last_by_page: dict[str, str] = {}
            for r in doc_records:
                last_by_page.setdefault(r.page_id, r.day)
                urls.append({"loc": canonical(r.path), "lastmod": r.day, "priority": "0.7"})
            for page_id, last in last_by_page.items():
                urls.append(
                    {"loc": canonical(dc.doc_path(page_id)), "lastmod": last, "priority": "0.6"}
                )

        (site_dir / "sitemap.xml").write_text(
            renderer.render_sitemap({"urls": urls}), encoding="utf-8"
        )

        # sitemap-news.xml: solo articoli con pagina SSG dedicata E pubblicati
        # nelle ultime 48h (requisito Google News)
        now = datetime.now(UTC)
        news_cutoff = now - timedelta(hours=48)
        news_entries: list[dict[str, str]] = []
        for item in feed.items:
            if not is_indexable(item) or item.id not in item_slugs:
                continue
            if item.published_at < news_cutoff:
                continue
            slug = item_slugs[item.id]
            news_entries.append(
                {
                    "loc": canonical(f"/archivio/{y}/{m}/{d}/{slug}/"),
                    # Data di pubblicazione SUL SITO (questo run), non quella
                    # della fonte: Google News valuta la freschezza della
                    # pagina indicizzata, non dell'articolo originale.
                    "publication_date": feed.generated_at.isoformat(),
                    "title": item.title_it,
                }
            )
        (site_dir / "sitemap-news.xml").write_text(
            renderer.render_sitemap_news({"entries": news_entries}), encoding="utf-8"
        )

        entries = [
            {
                "title": item.title_it,
                "url": (
                    canonical(f"/archivio/{y}/{m}/{d}/{item_slugs.get(item.id, 'untitled')}/")
                    if is_indexable(item) and item.id in item_slugs
                    else item.url
                ),
                "updated": item.fetched_at.isoformat(),
                "published": item.published_at.isoformat(),
                "summary": item.summary_it,
                "tags": list(item.tags or []),
            }
            for item in feed.items[:50]
        ]
        (site_dir / "feed.xml").write_text(
            renderer.render_feed_xml(
                {
                    "site_url": SITE_URL,
                    "updated": feed.generated_at.isoformat(),
                    "entries": entries,
                }
            ),
            encoding="utf-8",
        )

        (site_dir / "robots.txt").write_text(
            renderer.render_robots_txt(
                {
                    "allow_indexing": allow_indexing,
                    "site_url": SITE_URL,
                }
            ),
            encoding="utf-8",
        )

        # item_index.json: id -> site_path degli item con pagina propria, in
        # tutto l'archivio. Il client (app.js) non puo' ricostruire lo slug
        # di un articolo da solo (dipende da un contatore di disambiguazione
        # calcolato lato Python sull'intero batch del giorno): senza questo
        # indice, la ricerca cross-archivio linkava sempre allo snapshot del
        # giorno invece che alla pagina dell'articolo.
        item_index_json = {iid: meta["site_path"] for iid, meta in self._build_item_index().items()}
        data_dir = site_dir / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "item_index.json").write_text(
            json.dumps(item_index_json, indent=2), encoding="utf-8"
        )

    # --- Top Week (rolling 7-day top 10) ---

    @staticmethod
    def _select_google_updates(
        items: list[Item], limit: int = 10, min_importance: int = 3
    ) -> list[Item]:
        """Seleziona gli aggiornamenti da FONTE Google da mostrare in evidenza su
        /top-settimana/: solo item provenienti da fonti ufficiali Google
        (``is_google_source``) o modifiche alle linee guida rilevate dal doc
        watcher (``is_doc_change``, la cui fonte è la documentazione Google).
        Esclude gli articoli di terze parti che parlano di Google. Filtra sotto
        una soglia di importanza (esclude gli annunci di eventi a bassa
        importanza), ordina per importanza e recency, limita a ``limit``."""
        selected = [
            i
            for i in items
            if (is_google_source(i.source.id) or i.is_doc_change) and i.importance >= min_importance
        ]
        selected.sort(key=lambda i: (i.importance, i.published_at), reverse=True)
        return selected[:limit]

    def _ssg_top_week(
        self,
        renderer: HtmlRenderer,
        current_feed: Feed,
        site_dir: Path,
        allow_indexing: bool,
        item_slugs: dict[str, str],
        day_iso: str,
    ) -> None:
        seven_days_ago = datetime.now(UTC) - timedelta(days=7)
        combined_items: list[Item] = []
        seen_urls: set[str] = set()
        # Giorno d'archivio di ogni item: serve come destinazione di ripiego
        # per gli item senza pagina propria (es. i doc_watcher, che condividono
        # tutti lo stesso url della pagina di changelog monitorata — solo la
        # primissima occorrenza nell'intero archivio riceve una pagina in
        # _build_item_index, le successive restavano linkate alla fonte
        # esterna anche quando finivano in top10 o tra gli aggiornamenti
        # Google della settimana). Stesso pattern di _ssg_category_tag_hubs.
        item_day: dict[str, str] = {}

        # Items del feed corrente prima (priorità su dedup)
        for item in current_feed.items:
            if item.url not in seen_urls:
                combined_items.append(item)
                seen_urls.add(item.url)
                item_day[item.id] = day_iso

        # Items da archivio (esclude il giorno corrente)
        archive_files = sorted(
            (
                p
                for p in self._archive_dir.glob("*.json")
                if p.stem != "index" and p.stem != day_iso
            ),
            reverse=True,
        )
        for path in archive_files[:7]:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                feed = Feed.model_validate(data)
            except Exception:
                continue
            if feed.generated_at < seven_days_ago:
                continue
            for item in feed.items:
                if item.url in seen_urls:
                    continue
                combined_items.append(item)
                seen_urls.add(item.url)
                item_day[item.id] = path.stem

        if not combined_items:
            return

        ranker = Ranker(self._doc_page_importance)
        ranked = ranker.rank(combined_items)
        items_by_id = {i.id: i for i in combined_items}

        # Metadata (slug/site_path) degli item con pagina interna in
        # QUALSIASI giorno dell'archivio: prima solo gli item del feed di
        # oggi potevano linkare alla propria pagina, quelli degli altri 6
        # giorni finivano sempre linkati all'URL esterno della fonte anche
        # quando avevano gia' una pagina propria.
        item_idx = self._build_item_index()

        def resolve_link(item: Item) -> tuple[str, bool]:
            url, internal = _resolve_article_link(
                item, item_idx, item_slugs, day_iso, self._doc_change_links()
            )
            if not internal and item.id in item_day:
                dy, dm, dd = item_day[item.id].split("-")
                return f"/archivio/{dy}/{dm}/{dd}/", True
            return url, internal

        top10_cards: list[str] = []
        top10_itemlist: list[dict[str, str]] = []
        for idx, item_id in enumerate(ranked.top10, start=1):
            item = items_by_id.get(item_id)
            if not item:
                continue

            article_url, is_internal = resolve_link(item)

            ctx = {
                "item": item.model_dump(mode="json"),
                "search_blob": _build_search_blob(item),
                "short_id": _short_id(item),
                "relative_date": _relative_date(item.published_at),
                "absolute_date": _absolute_date(item.published_at),
                "stars": _stars(item.importance),
                "tags": item.tags,
                "article_url": article_url,
                "is_internal_link": is_internal,
                "order": idx,
            }
            top10_cards.append(renderer.render_raw("partials/_card_top10.html.jinja", ctx))

            # ItemList schema: solo URL interne (evita di "annunciare" URL
            # esterne come se fossero nostre)
            if is_internal:
                top10_itemlist.append({"url": canonical(article_url), "name": item.title_it})
            else:
                top10_itemlist.append({"url": canonical("/top-settimana/"), "name": item.title_it})

        # Sezione "Aggiornamenti Google della settimana": gli item google_updates
        # e le modifiche alle linee guida degli ultimi 7 giorni, in evidenza a
        # prescindere dal ranking generico della top 10.
        google_cards: list[str] = []
        google_updates = self._select_google_updates(combined_items)
        for idx, item in enumerate(google_updates, start=1):
            article_url, is_internal = resolve_link(item)
            google_cards.append(
                renderer.render_raw(
                    "partials/_card_top10.html.jinja",
                    {
                        "item": item.model_dump(mode="json"),
                        "search_blob": _build_search_blob(item),
                        "short_id": _short_id(item),
                        "relative_date": _relative_date(item.published_at),
                        "absolute_date": _absolute_date(item.published_at),
                        "stars": _stars(item.importance),
                        "tags": item.tags,
                        "article_url": article_url,
                        "is_internal_link": is_internal,
                        "order": idx,
                    },
                )
            )

        meta_line = (
            f"SYSTEM STATUS: OPTIMAL // ROLLING 7D // "
            f"{len(combined_items)} ARTICOLI ANALIZZATI // TOP 10"
        )

        ctx = {
            "page_title": "Novità SEO della settimana: le 10 notizie che contano",
            "page_description": (
                "Le 10 notizie SEO e AI più rilevanti degli ultimi 7 giorni, "
                "aggiornate ogni mattina."
            ),
            "canonical_url": canonical("/top-settimana/"),
            "active_nav": "top-week",
            "noindex": not allow_indexing,
            "meta_line": meta_line,
            "google_cards": google_cards,
            "top10_cards": top10_cards,
            "top10_itemlist": top10_itemlist,
            "top10_itemlist_name": "Top 10 della settimana — Osservatorio SEO",
            "breadcrumbs": [
                {"name": "Home", "url": canonical("/")},
                {"name": "Top Settimana", "url": canonical("/top-settimana/")},
            ],
        }
        html = renderer.render_top_week(ctx)
        target = site_dir / "top-settimana"
        target.mkdir(parents=True, exist_ok=True)
        (target / "index.html").write_text(html, encoding="utf-8")
