#!/usr/bin/env python3
"""
rss_headline_fetcher.py — Fetch headlines from RSS/Atom news feeds and save
them to JSON or CSV.

Why RSS instead of scraping the homepage?
------------------------------------------
Most news sites publish an official RSS/Atom feed meant for exactly this
purpose (readers, aggregators, bots). It's far more reliable than scraping
a homepage because:
  - The site *wants* this data consumed programmatically, so anti-bot
    protection (Cloudflare, etc.) generally doesn't block it.
  - The format (title, link, publish date) is structured and stable,
    unlike homepage HTML which changes with every redesign.

This script supports both RSS 2.0 (<item>) and Atom (<entry>) feeds.

Usage
-----
    python rss_headline_fetcher.py --feed https://www.dawn.com/feeds/home
    python rss_headline_fetcher.py --feed URL1 --feed URL2 -o headlines.csv
    python rss_headline_fetcher.py --feed URL --keyword "cricket" -o out.json
    python rss_headline_fetcher.py --feeds-file sources.txt --max-per-source 10

Exit codes: 0 on success (even if some feeds failed), 1 on a fatal error
(no valid feeds given, cannot write output file).
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional

import requests

logger = logging.getLogger("rss_headline_fetcher")

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) HeadlineFetcherBot/1.0 "
    "(+https://example.com/bot-info)"
)
DEFAULT_TIMEOUT = 10
DEFAULT_DELAY = 1.0

# Atom feeds use this namespace for <entry>, <title>, <link>, etc.
ATOM_NS = {"atom": "http://www.w3.org/2005/Atom"}


# ----------------------------------------------------------------------------
# Data model
# ----------------------------------------------------------------------------

@dataclass
class Headline:
    title: str
    url: str
    time: Optional[str]
    source: str


# ----------------------------------------------------------------------------
# Logging / CLI
# ----------------------------------------------------------------------------

def setup_logging(verbose: bool, log_file: Optional[str]) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    fmt = "%(asctime)s [%(levelname)s] %(message)s"
    handlers = [logging.StreamHandler(sys.stderr)]
    if log_file:
        handlers.append(logging.FileHandler(log_file, mode="a", encoding="utf-8"))
    logging.basicConfig(level=level, format=fmt, handlers=handlers, force=True)


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fetch headlines from RSS/Atom feeds and save to JSON or CSV.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--feed", action="append", dest="feeds", default=[],
        help="An RSS/Atom feed URL. Repeat --feed for multiple sources.",
    )
    parser.add_argument(
        "--feeds-file", default=None,
        help="Path to a text file with one feed URL per line (# comments and blank lines ignored).",
    )
    parser.add_argument(
        "-o", "--output", default="headlines.json",
        help="Output file path; .json or .csv (default: headlines.json)",
    )
    parser.add_argument(
        "--keyword", default=None,
        help="Only keep headlines whose title contains this keyword (case-insensitive).",
    )
    parser.add_argument(
        "--max-per-source", type=int, default=None,
        help="Limit how many headlines are kept per feed.",
    )
    parser.add_argument(
        "--delay", type=float, default=DEFAULT_DELAY,
        help=f"Delay in seconds between feed requests (default: {DEFAULT_DELAY}).",
    )
    parser.add_argument(
        "--timeout", type=float, default=DEFAULT_TIMEOUT,
        help=f"Per-request timeout in seconds (default: {DEFAULT_TIMEOUT}).",
    )
    parser.add_argument(
        "--user-agent", default=DEFAULT_USER_AGENT, help="User-Agent header to send."
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable debug-level logging.")
    parser.add_argument("--log-file", default=None, help="Optional path to also write logs to a file.")
    return parser.parse_args(argv)


def load_feeds(args: argparse.Namespace) -> list[str]:
    feeds = list(args.feeds)
    if args.feeds_file:
        path = Path(args.feeds_file)
        if not path.exists():
            raise FileNotFoundError(f"Feeds file not found: {path}")
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                feeds.append(line)
    seen, deduped = set(), []
    for f in feeds:
        if f not in seen:
            seen.add(f)
            deduped.append(f)
    return deduped


# ----------------------------------------------------------------------------
# Fetching & parsing
# ----------------------------------------------------------------------------

def fetch_feed(url: str, user_agent: str, timeout: float) -> Optional[bytes]:
    headers = {"User-Agent": user_agent, "Accept": "application/rss+xml, application/atom+xml, text/xml, */*"}
    try:
        resp = requests.get(url, headers=headers, timeout=timeout)
        resp.raise_for_status()
        return resp.content
    except requests.exceptions.Timeout:
        logger.error("Timed out fetching feed %s", url)
    except requests.exceptions.HTTPError as e:
        logger.error("HTTP error fetching feed %s: %s", url, e)
    except requests.exceptions.ConnectionError as e:
        logger.error("Connection error fetching feed %s: %s", url, e)
    except requests.exceptions.RequestException as e:
        logger.error("Failed to fetch feed %s: %s", url, e)
    return None


def _text(el: Optional[ET.Element]) -> Optional[str]:
    if el is None or el.text is None:
        return None
    return el.text.strip() or None


def parse_rss_items(root: ET.Element, source: str) -> list[Headline]:
    """Parse RSS 2.0 <channel><item> entries."""
    results = []
    for item in root.findall(".//item"):
        title = _text(item.find("title"))
        link = _text(item.find("link"))
        pub_date = _text(item.find("pubDate")) or _text(item.find("{http://purl.org/dc/elements/1.1/}date"))
        if not title or not link:
            continue
        results.append(Headline(title=title, url=link, time=pub_date, source=source))
    return results


def parse_atom_entries(root: ET.Element, source: str) -> list[Headline]:
    """Parse Atom <feed><entry> entries."""
    results = []
    for entry in root.findall("atom:entry", ATOM_NS):
        title = _text(entry.find("atom:title", ATOM_NS))
        link_el = entry.find("atom:link[@rel='alternate']", ATOM_NS)
        if link_el is None:
            link_el = entry.find("atom:link", ATOM_NS)
        link = link_el.get("href") if link_el is not None else None
        updated = _text(entry.find("atom:updated", ATOM_NS)) or _text(entry.find("atom:published", ATOM_NS))
        if not title or not link:
            continue
        results.append(Headline(title=title, url=link, time=updated, source=source))
    return results


def parse_feed(content: bytes, source: str) -> list[Headline]:
    try:
        root = ET.fromstring(content)
    except ET.ParseError as e:
        logger.error("Feed from %s is not valid XML: %s", source, e)
        return []

    tag = root.tag.lower()
    if tag.endswith("rss") or root.find(".//item") is not None:
        headlines = parse_rss_items(root, source)
        if headlines:
            return headlines

    if tag.endswith("feed") or root.find("atom:entry", ATOM_NS) is not None:
        headlines = parse_atom_entries(root, source)
        if headlines:
            return headlines

    logger.warning("Feed from %s did not look like RSS or Atom (root tag: %s)", source, root.tag)
    return []


def fetch_source(url: str, user_agent: str, timeout: float) -> list[Headline]:
    content = fetch_feed(url, user_agent, timeout)
    if content is None:
        return []
    return parse_feed(content, source=url)


# ----------------------------------------------------------------------------
# Filtering & saving
# ----------------------------------------------------------------------------

def filter_headlines(
    headlines: list[Headline], keyword: Optional[str], max_per_source: Optional[int]
) -> list[Headline]:
    if keyword:
        kw = keyword.lower()
        headlines = [h for h in headlines if kw in h.title.lower()]

    if max_per_source:
        capped, counts = [], {}
        for h in headlines:
            counts.setdefault(h.source, 0)
            if counts[h.source] < max_per_source:
                capped.append(h)
                counts[h.source] += 1
        headlines = capped

    return headlines


def save_results(headlines: list[Headline], output_path: Path) -> None:
    ext = output_path.suffix.lower()
    output_path.parent.mkdir(parents=True, exist_ok=True)

    if ext == ".json":
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump([asdict(h) for h in headlines], f, ensure_ascii=False, indent=2)
    elif ext == ".csv":
        with open(output_path, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=["title", "url", "time", "source"])
            writer.writeheader()
            for h in headlines:
                writer.writerow(asdict(h))
    else:
        raise ValueError(f"Unsupported output extension '{ext}' — use .json or .csv")


# ----------------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------------

def main(argv=None) -> int:
    args = parse_args(argv)
    setup_logging(args.verbose, args.log_file)

    try:
        feeds = load_feeds(args)
    except FileNotFoundError as e:
        logger.error("%s", e)
        return 1

    if not feeds:
        logger.error("No feeds given. Use --feed (repeatable) and/or --feeds-file.")
        return 1

    output_path = Path(args.output)
    if output_path.suffix.lower() not in (".json", ".csv"):
        logger.error("Output file must end in .json or .csv (got: %s)", output_path.suffix)
        return 1

    all_headlines: list[Headline] = []
    for i, url in enumerate(feeds):
        logger.info("Fetching [%d/%d]: %s", i + 1, len(feeds), url)
        try:
            headlines = fetch_source(url, args.user_agent, args.timeout)
            logger.info("  -> found %d headline(s)", len(headlines))
            all_headlines.extend(headlines)
        except Exception as e:
            logger.error("Unexpected error fetching %s: %s", url, e)

        if i < len(feeds) - 1:
            time.sleep(args.delay)

    all_headlines = filter_headlines(all_headlines, args.keyword, args.max_per_source)

    try:
        save_results(all_headlines, output_path)
    except Exception as e:
        logger.error("Failed to write output file: %s", e)
        return 1

    logger.info("Saved %d headline(s) to %s", len(all_headlines), output_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
