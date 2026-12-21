"""Orchestratore: chiama fetcher → normalizer → summarizer → ranker → publisher."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from osservatorio_seo.config import (
    DocWatcherPage,
    Settings,
    load_doc_watcher,
    load_sources,
)
from osservatorio_seo.doc_changes import change_path
from osservatorio_seo.doc_watcher.health import HEALTH_FILE, WatchHealth
from osservatorio_seo.doc_watcher.state import StateStore
from osservatorio_seo.doc_watcher.watcher import MIN_TEXT_CHARS, DocChangeResult, DocWatcher
from osservatorio_seo.fetchers.base import Fetcher
from osservatorio_seo.fetchers.playwright_fetcher import PlaywrightFetcher
from osservatorio_seo.fetchers.rss import RSSFetcher
from osservatorio_seo.fetchers.scraper import ScraperFetcher
from osservatorio_seo.http_client import HttpClient
from osservatorio_seo.jina_reader import JinaReader
from osservatorio_seo.models import (
    DocChange,
    DocWatcherStatus,
    FailedSource,
    Feed,
    FeedStats,
    Item,
    RawItem,
    Source,
)
from osservatorio_seo.normalizer import Normalizer
from osservatorio_seo.premium_writer import PremiumWriter
from osservatorio_seo.publisher import Publisher
from osservatorio_seo.ranker import Ranker
from osservatorio_seo.seen_urls import SeenUrlStore
from osservatorio_seo.seo import canonical
from osservatorio_seo.sources import is_event_item, override_importance
from osservatorio_seo.summarizer import Summarizer, SummarizerBudgetExceededError
from osservatorio_seo.tags import normalize_tags

logger = logging.getLogger(__name__)
ROME_TZ = ZoneInfo("Europe/Rome")


class Pipeline:
    def __init__(
        self,
        settings: Settings,
        sources_path: Path,
        doc_watcher_path: Path,
        site_data_dir: Path | None = None,
    ) -> None:
        self._settings = settings
        self._sources_path = sources_path
        self._doc_watcher_path = doc_watcher_path
        self._site_data_dir = site_data_dir

    async def run(self) -> Feed:
        now_utc = datetime.now(UTC)
        now_local = now_utc.astimezone(ROME_TZ)
        run_id = now_local.strftime("%Y-%m-%d-%H%M")

        sources = load_sources(self._sources_path)
        doc_pages = load_doc_watcher(self._doc_watcher_path)

        async with HttpClient(
            max_concurrent_per_host=self._settings.max_concurrent_per_host,
            timeout_s=self._settings.request_timeout_s,
        ) as http:
            fetchers: dict[str, Fetcher] = {
                "rss": RSSFetcher(http),
                "scraper": ScraperFetcher(http),
                "playwright": PlaywrightFetcher(self._settings.playwright_timeout_s),
            }
            raw_items, failed_sources, empty_sources = await self._fetch_all(sources, fetchers)

            state = StateStore(self._settings.state_dir)
            playwright = fetchers["playwright"]
            assert isinstance(playwright, PlaywrightFetcher)
            doc_watcher = DocWatcher(
                http=http,
                state=state,
                min_text_chars=MIN_TEXT_CHARS,
                renderer=playwright.render,
            )
            doc_results, doc_statuses = await self._check_doc_pages(doc_pages, doc_watcher)

        # Con Jina attivo il filtro sul contenuto corto si sposta a valle
        # dell'arricchimento: qui scarterebbe le fonti il cui feed non porta
        # testo, che sono proprio quelle che Jina serve a recuperare.
        normalizer = Normalizer(
            max_age_hours=self._settings.normalizer_max_age_hours,
            min_content_chars=0 if self._settings.jina_api_key else 20,
        )
        sources_by_id = {s.id: s for s in sources}
        normalized = normalizer.normalize(raw_items, sources_by_id)

        # Con una finestra di freschezza di 72h lo stesso item puo' ricomparire
        # in `normalized` per piu' run consecutivi: seen_urls.json ricorda
        # quali sono gia' stati riassunti con successo per non pagare di nuovo
        # il summarizer AI. Un item che fallisce la summarization NON viene
        # marcato: verra' ritentato al prossimo run (stesso principio dei
        # doc-change, vedi _summarize_doc_changes).
        seen_urls = SeenUrlStore(
            self._settings.seen_urls_path,
            retention_hours=self._settings.seen_url_retention_hours,
            # Al primo run il file non esiste: si semina dagli archivi recenti,
            # altrimenti la finestra a 72h ripubblicherebbe come nuovi gli item
            # dei giorni precedenti.
            bootstrap_archive_dir=self._settings.archive_dir,
        )
        to_summarize = [raw for raw in normalized if raw.url not in seen_urls]
        skipped_seen = len(normalized) - len(to_summarize)
        if skipped_seen:
            logger.info("seen_urls: %d item gia' processati, saltati", skipped_seen)

        # Sindacazione: lo stesso pezzo ricompare il giorno dopo su un'altra
        # testata, con URL diverso. Il dedup del Normalizer non lo vede
        # (lavora dentro un run), il filtro per URL nemmeno. Lo si riconosce
        # dal titolo, che nei casi reali dell'archivio resta identico.
        fresh: list[RawItem] = []
        for raw in to_summarize:
            known = seen_urls.seen_title(raw.title)
            if known is None:
                fresh.append(raw)
            else:
                logger.info("titolo gia' pubblicato, saltato: %r (era %r)", raw.title, known)
        if len(fresh) != len(to_summarize):
            logger.info(
                "sindacazione: %d item con titolo gia' pubblicato, saltati",
                len(to_summarize) - len(fresh),
            )
        to_summarize = fresh

        # Jina Reader: le fonti RSS espongono spesso solo un excerpt breve
        # (vedi RSSFetcher._extract_content), il summarizer lavorerebbe su
        # poche centinaia di caratteri. Arricchisce solo gli item che
        # verranno davvero riassunti (dopo dedup + filtro seen_urls), per
        # non sprecare chiamate su item scartati. No-op se JINA_API_KEY manca.
        if self._settings.jina_api_key:
            async with HttpClient(timeout_s=self._settings.jina_timeout_s) as jina_http:
                jina_reader = JinaReader(jina_http, self._settings.jina_api_key)
                to_summarize, jina_attempted, jina_failed = await jina_reader.enrich(to_summarize)
            if jina_attempted:
                logger.info("jina reader: %d tentativi, %d falliti", jina_attempted, jina_failed)

            # Filtro sul contenuto corto, spostato qui: un item che nemmeno
            # dopo Jina ha testo utile non va mandato al summarizer, che
            # scriverebbe un riassunto sul solo titolo.
            before = len(to_summarize)
            to_summarize = [r for r in to_summarize if len(r.content.strip()) >= 20]
            if before != len(to_summarize):
                logger.info(
                    "scartati %d item senza contenuto utile neppure dopo Jina",
                    before - len(to_summarize),
                )

        summarizer = Summarizer(
            api_key=self._settings.openrouter_api_key,
            primary_model=self._settings.summarizer_model,
            fallback_models=self._settings.fallback_models,
            max_cost_eur=self._settings.max_ai_cost_eur_per_run,
        )
        items, ai_cost, sum_attempted, sum_failed = await self._summarize_all(
            to_summarize, sources_by_id, summarizer
        )
        for item in items:
            seen_urls.mark_seen(item.url, item.title_original)
        seen_urls.save()

        doc_items, doc_cost, doc_attempted, doc_failed = await self._summarize_doc_changes(
            doc_results, doc_pages, summarizer, state
        )
        items.extend(doc_items)
        ai_cost += doc_cost
        sum_attempted += doc_attempted
        sum_failed += doc_failed

        # Deep analysis enrichment: solo per item 5-stelle non-event non-doc_change
        premium_writer = PremiumWriter(api_key=self._settings.openrouter_api_key)
        raw_by_url = {r.url: r for r in normalized}
        deep_cost = await self._enrich_critical_items(items, raw_by_url, premium_writer)
        ai_cost += deep_cost

        ranker = Ranker({p.id: p.importance for p in doc_pages})
        ranked = ranker.rank(items)

        stats = FeedStats(
            sources_checked=len(sources),
            sources_failed=len(failed_sources),
            sources_empty=len(empty_sources),
            items_collected=len(raw_items),
            items_after_dedup=len(normalized),
            doc_changes_detected=sum(1 for r in doc_results if r.changed),
            ai_cost_eur=round(ai_cost, 4),
            summarize_attempted=sum_attempted,
            summarize_failed=sum_failed,
        )
        feed = Feed(
            generated_at=now_utc,
            generated_at_local=now_local,
            timezone="Europe/Rome",
            run_id=run_id,
            stats=stats,
            top10=ranked.top10,
            categories=ranked.categories,
            items=items,
            doc_watcher_status=doc_statuses,
            failed_sources=failed_sources,
        )

        # Un run senza item non deve toccare il sito.
        #
        # La homepage e' renderizzata dal feed corrente: pubblicare un feed
        # vuoto la lascia senza articoli. E' successo il 2026-09-07, con un
        # secondo run lanciato 25 minuti dopo il primo: i 17 item in finestra
        # erano tutti gia' usciti, seen_urls li ha correttamente saltati, e
        # la home e' rimasta bianca. Non e' un errore da segnalare - il
        # feed_health considera sano un run con zero tentativi di summary -
        # e' semplicemente un giorno senza notizie nuove: si tiene in piedi
        # l'edizione precedente invece di cancellarla.
        if not items:
            logger.info("nessun item nuovo: si mantiene l'edizione precedente, niente publish")
            return feed

        publisher = Publisher(
            data_dir=self._settings.data_dir,
            archive_dir=self._settings.archive_dir,
            site_data_dir=self._site_data_dir,
        )
        feed = publisher.publish(feed)
        # Snapshot di sources + doc_watcher pages per /docs/ SSG
        publisher.publish_config_snapshot(sources, doc_pages)
        # SSG: genera tutti gli HTML statici (homepage, archivio, articoli,
        # hub, docs, about, sitemap, feed.xml, robots.txt, top-settimana)
        site_dir = self._site_data_dir.parent if self._site_data_dir else Path("site")
        publisher.publish_ssg(
            feed,
            sources,
            doc_pages,
            templates_dir=Path("templates"),
            site_dir=site_dir,
            allow_indexing=True,
        )
        return feed

    async def _fetch_all(
        self, sources: list[Source], fetchers: dict[str, Fetcher]
    ) -> tuple[list[RawItem], list[FailedSource], list[str]]:
        raw_items: list[RawItem] = []
        failed: list[FailedSource] = []
        empty: list[str] = []

        async def fetch_one(src: Source) -> None:
            fetcher = fetchers.get(src.fetcher)
            if fetcher is None:
                failed.append(FailedSource(id=src.id, error=f"no fetcher for {src.fetcher}"))
                return
            try:
                items = await asyncio.wait_for(
                    fetcher.fetch(src),
                    timeout=self._settings.fetcher_timeout_s,
                )
                if not items:
                    logger.warning("source %s returned 0 items", src.id)
                    empty.append(src.id)
                raw_items.extend(items)
            except Exception as e:  # noqa: BLE001
                logger.warning("source %s failed: %s", src.id, e)
                failed.append(FailedSource(id=src.id, error=type(e).__name__ + ": " + str(e)[:200]))

        await asyncio.gather(*(fetch_one(s) for s in sources))
        return raw_items, failed, empty

    async def _check_doc_pages(
        self, pages: list[DocWatcherPage], watcher: DocWatcher
    ) -> tuple[list[DocChangeResult], list[DocWatcherStatus]]:
        results: list[DocChangeResult] = []
        statuses: list[DocWatcherStatus] = []
        health = WatchHealth(Path(self._settings.state_dir) / HEALTH_FILE)
        today = datetime.now(ROME_TZ).strftime("%Y-%m-%d")
        for page in pages:
            try:
                r = await watcher.check(page)
                results.append(r)
                statuses.append(
                    DocWatcherStatus(page_id=page.id, last_checked=r.checked_at, changed=r.changed)
                )
                health.record_success(page.id)
            except Exception as e:  # noqa: BLE001
                logger.warning("doc page %s failed: %s", page.id, e)
                health.record_failure(page.id, str(e), today, alert_enabled=page.alert)
        health.prune({p.id for p in pages})
        health.save()
        for page_id, h in health.alerts().items():
            logger.error(
                "doc page %s non leggibile da %d giorni (dal %s): %s",
                page_id,
                h.failing_days,
                h.failing_since,
                h.last_error,
            )
        return results, statuses

    async def _summarize_all(
        self,
        normalized: list[RawItem],
        sources_by_id: dict[str, Source],
        summarizer: Summarizer,
    ) -> tuple[list[Item], float, int, int]:
        items: list[Item] = []
        total_cost = 0.0
        attempted = 0
        failed = 0

        for idx, raw in enumerate(sorted(normalized, key=lambda r: r.published_at), start=1):
            source = sources_by_id[raw.source_id]
            attempted += 1
            try:
                summary = await summarizer.summarize_item(raw, source)
            except SummarizerBudgetExceededError as e:
                logger.warning("tetto di spesa raggiunto, interrompo la summarization: %s", e)
                attempted -= 1  # non e' stato un vero tentativo, nessuna chiamata fatta
                break
            except Exception as e:  # noqa: BLE001
                logger.warning("summarize failed for %s: %s", raw.url, e)
                failed += 1
                continue
            date_str = datetime.now(ROME_TZ).strftime("%Y-%m-%d")
            normalized_tags = normalize_tags(summary.tags)
            items.append(
                Item(
                    id=f"item_{date_str}_{idx:03d}",
                    title_original=raw.title,
                    title_it=summary.title_it,
                    summary_it=summary.summary_it,
                    url=raw.url,
                    source=source,
                    category=summary.category,
                    tags=normalized_tags,
                    importance=override_importance(
                        source.id, summary.importance, normalized_tags, source.authority
                    ),
                    published_at=raw.published_at,
                    fetched_at=datetime.now(UTC),
                    is_doc_change=False,
                    language_original=raw.language_original,
                    summarizer_model=summary.model_used,
                    raw_hash="sha256:" + hashlib.sha256(raw.content.encode()).hexdigest()[:16],
                    also_in=raw.also_in,
                )
            )
            total_cost += summary.cost_eur
        return items, total_cost, attempted, failed

    async def _enrich_critical_items(
        self,
        items: list[Item],
        raw_by_url: dict[str, RawItem],
        writer: PremiumWriter,
    ) -> float:
        """Aggiunge DeepAnalysis agli item 5-stelle che la meritano.

        Filtri:
        - importance == 5
        - non è un item "evento" (Search Central Live, conferenze)
        - non è un doc_change (i diff hanno logica loro)
        - non ha già una deep_analysis attaccata (idempotenza)

        Falliamo gracefully: se PremiumWriter fa errore su un item, logghiamo
        warning e proseguiamo. Il resto della pipeline non deve bloccarsi.
        """
        total_cost = 0.0
        enriched = 0
        for item in items:
            if item.importance != 5:
                continue
            if item.is_doc_change:
                continue
            if is_event_item(item.tags):
                continue
            if item.deep_analysis is not None:
                continue
            raw = raw_by_url.get(item.url)
            raw_content = raw.content if raw else None
            try:
                analysis = await writer.analyze(item, raw_content=raw_content)
            except Exception as e:  # noqa: BLE001
                logger.warning("deep analysis failed for %s: %s", item.url, e)
                continue
            item.deep_analysis = analysis
            total_cost += analysis.cost_eur
            enriched += 1
            logger.info(
                "deep analysis: %s (%.4f€, %d words)",
                item.title_it[:60],
                analysis.cost_eur,
                len(analysis.detailed_description.split()),
            )
        if enriched:
            logger.info(
                "enriched %d critical items, deep analysis cost €%.4f",
                enriched,
                total_cost,
            )
        return total_cost

    async def _summarize_doc_changes(
        self,
        results: list[DocChangeResult],
        pages: list[DocWatcherPage],
        summarizer: Summarizer,
        state: StateStore,
    ) -> tuple[list[Item], float, int, int]:
        items: list[Item] = []
        total_cost = 0.0
        attempted = 0
        failed = 0
        pages_by_id = {p.id: p for p in pages}

        for idx, r in enumerate(results, start=1):
            if not r.changed:
                continue
            page = pages_by_id[r.page_id]
            attempted += 1
            try:
                summary = await summarizer.summarize_doc_change(
                    page_name=page.name, page_url=page.url, diff=r.diff
                )
            except SummarizerBudgetExceededError as e:
                logger.warning("tetto di spesa raggiunto, interrompo i doc-change: %s", e)
                attempted -= 1  # non e' stato un vero tentativo, nessuna chiamata fatta
                break
            except Exception as e:  # noqa: BLE001
                logger.warning("doc change summary failed for %s: %s", page.id, e)
                failed += 1
                # Lo state non viene aggiornato: la prossima run rivedra'
                # la stessa modifica e potra' ritentare il summary.
                continue
            # Summary OK: ora possiamo committare lo state in modo che la
            # modifica risulti "consumata" solo se l'item e' davvero stato pubblicato.
            # Diff e item con la stessa data (quella di Roma, del giorno
            # d'archivio): la pagina /modifiche/<doc>/<data>/ li abbina cosi'.
            date_str = datetime.now(ROME_TZ).strftime("%Y-%m-%d")
            state.save_diff(page.id, date_str, r.diff)
            state.save(page.id, r.current_hash, r.new_text)
            items.append(
                Item(
                    id=f"doc_{date_str}_{idx:03d}",
                    title_original=page.name,
                    title_it=summary.title_it,
                    summary_it=summary.summary_it,
                    url=page.url,
                    source=Source(
                        id="doc_watcher",
                        name="OsservatorioSEO Doc Watcher",
                        authority=10,
                        type="doc_change",
                        fetcher="rss",
                    ),
                    category=page.category,
                    tags=normalize_tags(summary.tags),
                    importance=summary.importance,
                    published_at=r.checked_at,
                    fetched_at=r.checked_at,
                    is_doc_change=True,
                    doc_change=DocChange(
                        page_id=page.id,
                        previous_hash=r.previous_hash or "",
                        current_hash=r.current_hash,
                        lines_added=r.lines_added,
                        lines_removed=r.lines_removed,
                        diff_url=canonical(change_path(page.id, date_str)),
                    ),
                    summarizer_model=summary.model_used,
                    raw_hash=r.current_hash,
                )
            )
            total_cost += summary.cost_eur
        return items, total_cost, attempted, failed
