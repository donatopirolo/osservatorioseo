"""CLI entrypoint."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from osservatorio_seo.config import load_settings
from osservatorio_seo.health import feed_health
from osservatorio_seo.pipeline import Pipeline

logger = logging.getLogger(__name__)


def main() -> None:
    parser = argparse.ArgumentParser(prog="osservatorio-seo")
    sub = parser.add_subparsers(dest="command", required=True)

    refresh = sub.add_parser("refresh", help="Run the daily pipeline")
    refresh.add_argument("--sources", type=Path, default=Path("config/sources.yml"))
    refresh.add_argument("--doc-watcher", type=Path, default=Path("config/doc_watcher.yml"))
    refresh.add_argument("--site-data", type=Path, default=Path("site/data"))

    refresh.add_argument(
        "--max-age-hours",
        type=int,
        default=None,
        help="Finestra di freschezza per questo run (default: 72h), per recuperare giorni persi",
    )

    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    if args.command == "refresh":
        settings = load_settings()
        if args.max_age_hours is not None:
            settings.normalizer_max_age_hours = args.max_age_hours
        pipeline = Pipeline(
            settings=settings,
            sources_path=args.sources,
            doc_watcher_path=args.doc_watcher,
            site_data_dir=args.site_data,
        )
        feed = asyncio.run(pipeline.run())
        print(
            f"OK — {len(feed.items)} items, top10={len(feed.top10)}, cost={feed.stats.ai_cost_eur}€"
        )
        healthy, reason = feed_health(feed)
        if not healthy:
            logger.error("run unhealthy: %s", reason)
            sys.exit(1)
        sys.exit(0)
