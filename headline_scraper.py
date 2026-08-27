#!/usr/bin/env python3
"""
headline_scraper.py — Fetch news headlines from one or more sites and save them
to JSON or CSV.

Features
--------
- Fetches pages with requests + parses with BeautifulSoup
- Extracts title, URL, and time (if available) per headline
- Checks robots.txt before fetching each domain and skips disallowed paths
- Adds a delay between requests (configurable, polite default)
- Handles network errors, timeouts, and bad HTTP responses without crashing
- Optional keyword filter (case-insensitive, matches in the title)
- Supports multiple source URLs in a single run
- Saves results to .json or .csv, inferred from the --output extension

Usage
-----
    python headline_scraper.py --url https://example-news.com
    python headline_scraper.py --url https://site1.com --url https://site2.com -o headlines.csv
    python headline_scraper.py --url https://example-news.com --keyword "election" -o out.json
    python headline_scraper.py --url https://example-news.com --selector "h2.headline a" --delay 2

How headline extraction works
------------------------------
Each site's HTML is different, so there's no single selector that works
everywhere. This tool uses, in order:
  1. A CSS selector you provide with --selector (most reliable — inspect the
     page and pick the element that wraps each headline link).
  2. A generic heuristic: it collects <a> tags nested inside <h1>/<h2>/<h3>
     tags, or whose class/id contains "headline" or "title" — a decent
     default for many news sites, but not guaranteed accurate.

Exit codes: 0 on success (even if some sources failed), 1 on a fatal error
(e.g. no valid sources, cannot write output file).
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import re
import sys
import time
import urllib.robotparser
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger("headline_scraper")

DEFAULT_USER_AGENT = "HeadlineScraperBot/1.0 (+https://example.com/bot-info)"
DEFAULT_TIMEOUT = 10  # seconds
DEFAULT_DELAY = 1.5   # seconds between requests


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
        description="Scrape headlines (title, URL, time) from one or more news sites.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--url", action="append", dest="urls", default=[],
        help="A source page URL to scrape. Repeat --url for multiple sources.",
    )
    parser.add_argument(
        "--sources-file", default=None,
        help="Path to a text file with one source URL per line (blank lines and lines "
             "starting with # are ignored). Combined with any --url flags.",
    )
    parser.add_argument(
        "-o", "--output", default="headlines.json",
        help="Output file path. Extension (.json or .csv) determines the format (default: headlines.json)",
    )
    parser.add_argument(
        "--selector", default=None,
        help='CSS selector matching each headline\'s <a> tag (or an ancestor containing one), '
             'e.g. "h2.headline a". If omitted, a generic heuristic is used.',
    )
    parser.add_argument(
        "--keyword", default=None,
        help="Only keep headlines whose title contains this keyword (case-insensitive).",
    )
    parser.add_argument(
        "--max-per-source", type=int, default=None,
        help="Limit how many headlines are kept per source.",
    )
    parser.add_argument(
        "--delay", type=float, default=DEFAULT_DELAY,
        help=f"Delay in seconds between requests (default: {DEFAULT_DELAY}).",
    )
    parser.add_argument(
        "--timeout", type=float, default=DEFAULT_TIMEOUT,
        help=f"Per-request timeout in seconds (default: {DEFAULT_TIMEOUT}).",
    )
    parser.add_argument(
        "--user-agent", default=DEFAULT_USER_AGENT,
        help="User-Agent header to send with requests.",
    )
    parser.add_argument(
        "--ignore-robots", action="store_true",
        help="Skip the robots.txt check. Not recommended — only use if you have permission.",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable debug-level logging.")
    parser.add_argument("--log-file", default=None, help="Optional path to also write logs to a file.")
    return parser.parse_args(argv)


def load_sources(args: argparse.Namespace) -> list[str]:
    sources = list(args.urls)
    if args.sources_file:
        path = Path(args.sources_file)
        if not path.exists():
            raise FileNotFoundError(f"Sources file not found: {path}")
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                sources.append(line)
    # De-duplicate while preserving order
    seen = set()
    deduped = []
    for s in sources:
        if s not in seen:
            seen.add(s)
            deduped.append(s)
    return deduped


# ----------------------------------------------------------------------------
# robots.txt handling
# ----------------------------------------------------------------------------

_robots_cache: dict[str, urllib.robotparser.RobotFileParser] = {}
_robots_unreachable: set[str] = set()


def is_allowed(url: str, user_agent: str, ignore_robots: bool) -> bool:
    if ignore_robots:
        return True
    parsed = urlparse(url)
    base = f"{parsed.scheme}://{parsed.netloc}"

    if base in _robots_unreachable:
        # We already tried and failed to reach robots.txt for this domain;
        # don't re-fetch it on every URL, and don't block scraping because
        # of a network problem unrelated to the site's actual policy.
        return True

    rp = _robots_cache.get(base)
    if rp is None:
        rp = urllib.robotparser.RobotFileParser()
        rp.set_url(urljoin(base, "/robots.txt"))
        try:
            rp.read()
        except Exception as e:
            logger.warning(
                "Could not read robots.txt for %s (%s); allowing this domain "
                "since we can't determine its policy",
                base, e,
            )
            _robots_unreachable.add(base)
            return True
        _robots_cache[base] = rp

    allowed = rp.can_fetch(user_agent, url)
    if not allowed:
        logger.warning("robots.txt disallows fetching %s — skipping", url)
    return allowed


# ----------------------------------------------------------------------------
# Fetching & parsing
# ----------------------------------------------------------------------------

def fetch_page(url: str, user_agent: str, timeout: float) -> Optional[str]:
    headers = {"User-Agent": user_agent}
    try:
        resp = requests.get(url, headers=headers, timeout=timeout)
        resp.raise_for_status()
        return resp.text
    except requests.exceptions.Timeout:
        logger.error("Timed out fetching %s", url)
    except requests.exceptions.HTTPError as e:
        logger.error("HTTP error fetching %s: %s", url, e)
    except requests.exceptions.ConnectionError as e:
        logger.error("Connection error fetching %s: %s", url, e)
    except requests.exceptions.RequestException as e:
        logger.error("Failed to fetch %s: %s", url, e)
    return None


def extract_time(anchor) -> Optional[str]:
    """Look for a <time> tag inside the anchor itself, or as a direct sibling
    within its immediate parent. Deliberately narrow in scope — searching
    further up the tree risks picking up an unrelated <time> tag that
    belongs to a different headline elsewhere on the page."""
    time_tag = anchor.find("time")
    if time_tag:
        return time_tag.get("datetime") or time_tag.get_text(strip=True)

    parent = anchor.parent
    if parent is not None and hasattr(parent, "find_all"):
        for sibling in parent.find_all("time", recursive=False):
            return sibling.get("datetime") or sibling.get_text(strip=True)
        # also check direct children of parent for a nested time tag
        # (covers e.g. <h2><a>...</a><span><time>...</time></span></h2>)
        for child in parent.find_all(recursive=False):
            if child is not anchor:
                t = child.find("time")
                if t:
                    return t.get("datetime") or t.get_text(strip=True)
    return None


def extract_headlines_generic(soup: BeautifulSoup, base_url: str) -> list[tuple[str, str, Optional[str]]]:
    results = []
    seen_urls = set()

    candidates = []
    for level in ("h1", "h2", "h3"):
        for heading in soup.find_all(level):
            a = heading.find("a", href=True)
            if a:
                candidates.append(a)

    # Also catch <a> tags explicitly marked as headline/title-like
    for a in soup.find_all("a", href=True):
        cls = " ".join(a.get("class", [])) + " " + (a.get("id") or "")
        if re.search(r"headline|title|article", cls, re.IGNORECASE):
            candidates.append(a)

    for a in candidates:
        title = a.get_text(strip=True)
        href = a.get("href")
        if not title or not href:
            continue
        full_url = urljoin(base_url, href)
        if full_url in seen_urls:
            continue
        seen_urls.add(full_url)
        results.append((title, full_url, extract_time(a)))

    return results


def extract_headlines_with_selector(
    soup: BeautifulSoup, base_url: str, selector: str
) -> list[tuple[str, str, Optional[str]]]:
    results = []
    seen_urls = set()
    for el in soup.select(selector):
        a = el if el.name == "a" else el.find("a", href=True)
        if not a or not a.get("href"):
            logger.debug("Selector matched an element with no usable <a href>: %s", el)
            continue
        title = a.get_text(strip=True)
        href = a["href"]
        if not title:
            continue
        full_url = urljoin(base_url, href)
        if full_url in seen_urls:
            continue
        seen_urls.add(full_url)
        results.append((title, full_url, extract_time(a)))
    return results


def scrape_source(
    url: str,
    selector: Optional[str],
    user_agent: str,
    timeout: float,
    ignore_robots: bool,
) -> list[Headline]:
    if not is_allowed(url, user_agent, ignore_robots):
        return []

    html = fetch_page(url, user_agent, timeout)
    if html is None:
        return []

    soup = BeautifulSoup(html, "html.parser")

    if selector:
        raw = extract_headlines_with_selector(soup, url, selector)
        if not raw:
            logger.warning("Selector %r matched nothing on %s", selector, url)
    else:
        raw = extract_headlines_generic(soup, url)

    if not raw:
        logger.warning("No headlines found on %s", url)

    source_name = urlparse(url).netloc
    return [Headline(title=t, url=u, time=tm, source=source_name) for t, u, tm in raw]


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
        capped = []
        counts: dict[str, int] = {}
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
        sources = load_sources(args)
    except FileNotFoundError as e:
        logger.error("%s", e)
        return 1

    if not sources:
        logger.error("No sources given. Use --url (repeatable) and/or --sources-file.")
        return 1

    output_path = Path(args.output)
    if output_path.suffix.lower() not in (".json", ".csv"):
        logger.error("Output file must end in .json or .csv (got: %s)", output_path.suffix)
        return 1

    all_headlines: list[Headline] = []
    for i, url in enumerate(sources):
        logger.info("Scraping [%d/%d]: %s", i + 1, len(sources), url)
        try:
            headlines = scrape_source(
                url, args.selector, args.user_agent, args.timeout, args.ignore_robots
            )
            logger.info("  -> found %d headline(s)", len(headlines))
            all_headlines.extend(headlines)
        except Exception as e:
            logger.error("Unexpected error scraping %s: %s", url, e)

        if i < len(sources) - 1:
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
