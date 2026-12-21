"""Doc Watcher: rileva modifiche a pagine di documentazione ufficiale."""

from __future__ import annotations

import difflib
import hashlib
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime

import html2text
from selectolax.parser import HTMLParser

from osservatorio_seo.config import DocWatcherPage
from osservatorio_seo.doc_watcher.state import StateStore
from osservatorio_seo.http_client import HttpClient

MAX_DIFF_CHARS = 50_000
# Quota di MAX_DIFF_CHARS riservata alla fine del diff (vedi _truncate_diff).
DIFF_TAIL_CHARS = 10_000
# Oltre questo prodotto (len_old * len_new, circa 5.000 x 5.000 caratteri) un
# blocco non si confronta carattere per carattere: conta come tutto cambiato.
MAX_CHAR_COMPARE = 25_000_000
MIN_CHANGED_CHARS = 80
# Sotto questa lunghezza il testo estratto non e' la pagina vera (selettore
# che prende solo un frammento, pagina vuota): la pipeline la passa al
# costruttore, i test unitari con testi brevi la lasciano a 0.
MIN_TEXT_CHARS = 300
# Pagine di blocco servite al posto del contenuto (Cloudflare, Akamai...).
# Solo su testi brevi: una pagina vera che parla di CAPTCHA non va scartata.
_BLOCK_PAGE_RE = re.compile(
    r"enable javascript and cookies|just a moment\.\.\.|checking your browser|"
    r"access denied|verify you are human|attention required",
    re.IGNORECASE,
)
_BLOCK_PAGE_MAX_CHARS = 3_000


# (url, selettore da aspettare) -> HTML renderizzato. In produzione e'
# PlaywrightFetcher.render; iniettato per non legare il watcher a Playwright.
Renderer = Callable[[str, str | None], Awaitable[str]]


class DocExtractError(RuntimeError):
    """Il selettore configurato non trova nulla nella pagina scaricata."""


@dataclass(frozen=True)
class DocChangeResult:
    page_id: str
    changed: bool
    previous_hash: str | None
    current_hash: str
    diff: str
    lines_added: int
    lines_removed: int
    checked_at: datetime
    new_text: str


class DocWatcher:
    def __init__(
        self,
        http: HttpClient,
        state: StateStore,
        min_changed_chars: int = MIN_CHANGED_CHARS,
        min_text_chars: int = 0,
        renderer: Renderer | None = None,
    ) -> None:
        self._renderer = renderer
        self._http = http
        self._state = state
        self._min_changed_chars = min_changed_chars
        self._min_text_chars = min_text_chars
        self._h2t = html2text.HTML2Text()
        self._h2t.ignore_links = True
        self._h2t.ignore_images = True
        self._h2t.body_width = 0

    async def check(self, page: DocWatcherPage) -> DocChangeResult:
        now = datetime.now(UTC)
        if page.type == "pdf":
            raw_text = await self._fetch_pdf(page.url)
        elif page.render:
            raw_text = await self._render_html(page.url, page.selector)
        else:
            raw_text = await self._fetch_html(page.url, page.selector)

        new_text = self._normalize(raw_text, page.noise_patterns)
        # Prima di toccare lo state: una pagina di blocco o un frammento non
        # devono mai diventare la baseline (e' successo con OpenAI, rimasta
        # per mesi "sorvegliata" su "Enable JavaScript and cookies").
        self._check_plausible(page, new_text)
        current_hash = "sha256:" + hashlib.sha256(new_text.encode("utf-8")).hexdigest()
        previous_hash = self._state.load_hash(page.id)
        previous_text = self._state.load_text(page.id)

        if previous_hash is None:
            self._state.save(page.id, current_hash, new_text)
            return DocChangeResult(
                page_id=page.id,
                changed=False,
                previous_hash=None,
                current_hash=current_hash,
                diff="",
                lines_added=0,
                lines_removed=0,
                checked_at=now,
                new_text=new_text,
            )

        if previous_hash == current_hash:
            return DocChangeResult(
                page_id=page.id,
                changed=False,
                previous_hash=previous_hash,
                current_hash=current_hash,
                diff="",
                lines_added=0,
                lines_removed=0,
                checked_at=now,
                new_text=new_text,
            )

        if not self._is_significant_change(previous_text or "", new_text):
            # NB: lo state NON viene aggiornato qui. La baseline resta quella
            # precedente cosi' le micro-modifiche si accumulano tra un run e
            # l'altro finche', sommate, superano MIN_CHANGED_CHARS invece di
            # essere perse una per una (ognuna sotto soglia da sola).
            return DocChangeResult(
                page_id=page.id,
                changed=False,
                previous_hash=previous_hash,
                current_hash=current_hash,
                diff="",
                lines_added=0,
                lines_removed=0,
                checked_at=now,
                new_text=new_text,
            )

        diff_lines = list(
            difflib.unified_diff(
                (previous_text or "").splitlines(),
                new_text.splitlines(),
                fromfile="prev",
                tofile="curr",
                n=2,
                lineterm="",
            )
        )
        diff = _truncate_diff("\n".join(diff_lines))
        added = sum(1 for line in diff_lines if line.startswith("+") and not line.startswith("+++"))
        removed = sum(
            1 for line in diff_lines if line.startswith("-") and not line.startswith("---")
        )

        # NB: su significant change NON salviamo lo state qui. Il commit
        # avviene in pipeline.py solo dopo che il summarizer ha avuto
        # successo, per evitare di "consumare" il diff in caso di fail.

        return DocChangeResult(
            page_id=page.id,
            changed=True,
            previous_hash=previous_hash,
            current_hash=current_hash,
            diff=diff,
            lines_added=added,
            lines_removed=removed,
            checked_at=now,
            new_text=new_text,
        )

    def _check_plausible(self, page: DocWatcherPage, text: str) -> None:
        if len(text) <= _BLOCK_PAGE_MAX_CHARS and _BLOCK_PAGE_RE.search(text):
            raise DocExtractError(f"{page.url}: pagina di blocco anti-bot al posto del contenuto")
        if len(text) < self._min_text_chars:
            raise DocExtractError(
                f"{page.url}: testo estratto troppo corto ({len(text)} caratteri), "
                "selettore sbagliato o pagina vuota"
            )

    async def _fetch_html(self, url: str, selector: str | None) -> str:
        # HttpClient.get() solleva gia' su status != 200 (vedi http_client.py).
        resp = await self._http.get(url)
        return self._extract(resp.text, url, selector)

    async def _render_html(self, url: str, selector: str | None) -> str:
        if self._renderer is None:
            raise DocExtractError(f"{url}: render richiesto ma nessun renderer configurato")
        html = await self._renderer(url, selector)
        return self._extract(html, url, selector)

    def _extract(self, html: str, url: str, selector: str | None) -> str:
        tree = HTMLParser(html)
        root = tree.css_first(selector) if selector else tree.body
        if root is None:
            raise DocExtractError(f"{url}: selector {selector!r} matched nothing")
        return self._h2t.handle(root.html or "")

    async def _fetch_pdf(self, url: str) -> str:
        import io

        import pdfplumber

        resp = await self._http.get(url)
        buf = io.BytesIO(resp.content)
        with pdfplumber.open(buf) as pdf:
            return "\n".join((page.extract_text() or "") for page in pdf.pages)

    def _normalize(self, text: str, noise_patterns: list[str]) -> str:
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        for pattern in noise_patterns:
            text = re.sub(pattern, "", text, flags=re.MULTILINE)
        return text.strip()

    def _changed_chars(self, old: str, new: str, stop_at: int | None = None) -> int:
        """Caratteri effettivamente toccati (insert/delete/replace), non una
        percentuale relativa alla lunghezza totale del testo: su una pagina
        lunga una frase nuova puo' essere sotto lo 0.3% ma restare comunque
        una modifica importante. Un blocco 'replace' conta max(len_old,
        len_new) per non contare due volte la stessa porzione sostituita.

        Prima si allineano le righe, poi si confrontano i caratteri solo dentro
        i blocchi diversi: SequenceMatcher sui caratteri dell'intero testo e'
        quadratico, e sulle Quality Rater Guidelines (390 mila caratteri) ha
        bloccato il refresh ogni giorno dall'11 al 21 dicembre 2026.

        ``stop_at``: smette di contare appena il totale ci arriva.
        """
        old_lines = old.splitlines(keepends=True)
        new_lines = new.splitlines(keepends=True)
        matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
        total = 0
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                continue
            total += _changed_chars_in_block("".join(old_lines[i1:i2]), "".join(new_lines[j1:j2]))
            if stop_at is not None and total >= stop_at:
                break
        return total

    def _is_significant_change(self, old: str, new: str) -> bool:
        if not old:
            return True
        threshold = self._min_changed_chars
        return self._changed_chars(old, new, stop_at=threshold) >= threshold


def _changed_chars_in_block(old: str, new: str) -> int:
    # Prefisso e suffisso comuni via subito: di solito resta solo la frase toccata.
    start = len(os.path.commonprefix([old, new]))
    old, new = old[start:], new[start:]
    end = len(os.path.commonprefix([old[::-1], new[::-1]]))
    if end:
        old, new = old[:-end], new[:-end]
    if not old or not new or len(old) * len(new) > MAX_CHAR_COMPARE:
        return max(len(old), len(new))
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    return sum(
        max(i2 - i1, j2 - j1) for tag, i1, i2, j1, j2 in matcher.get_opcodes() if tag != "equal"
    )


def _truncate_diff(diff: str) -> str:
    """Taglia il centro di un diff troppo lungo, tenendo inizio e fine.

    In fondo ai documenti lunghi c'e' spesso il registro delle modifiche (le
    Quality Rater Guidelines lo hanno in appendice): e' la parte che piu'
    serve a chi riassume.
    """
    if len(diff) <= MAX_DIFF_CHARS:
        return diff
    head = diff[: MAX_DIFF_CHARS - DIFF_TAIL_CHARS]
    tail = diff[-DIFF_TAIL_CHARS:]
    # La coda riparte da un blocco intero: righe spezzate o senza la loro
    # intestazione finirebbero attribuite all'ultimo blocco dell'inizio.
    hunk = tail.find("\n@@ ")
    if hunk != -1:
        tail = tail[hunk + 1 :]
    return f"{head}\n... [diff truncated]\n{tail}"
