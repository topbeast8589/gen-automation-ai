#!/usr/bin/env python3
"""Animal & pet behavior/facts topic discovery, verification, scoring, and dossier engine.

Uses Python 3.11 stdlib only, unauthenticated public science/animal feeds,
reader-first fetching via https://r.jina.ai/{target_url} with direct HTTP fallback,
and NVIDIA NIM (NVIDIA_API_KEY) for bounded structured synthesis/scoring.
Evergreen by default (freshness window optional via sources_catalog.json).
Zero new paid API keys. GROQ_API_KEY is never used.
"""
from __future__ import annotations

import argparse
import dataclasses
import email.utils
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def get_ist_tz():
    try:
        return ZoneInfo("Asia/Kolkata")
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=5, minutes=30), name="Asia/Kolkata")


IST = get_ist_tz()
DEFAULT_CATALOG_PATH = Path(__file__).with_name("sources_catalog.json")
NVIDIA_CHAT_URL = "https://integrate.api.nvidia.com/v1/chat/completions"
MAX_FETCH_BYTES = 1_048_576  # 1 MB
FETCH_TIMEOUT_SEC = 15
MIN_PROSE_CHARS = 400
LEGACY_CONCAT_RE = re.compile(r"(\?)\s*(\d{4}-\d{2}-\d{2}\s*\|)")
ALLEGATION_KEYWORDS = re.compile(
    r"\b(alleged|allegation|accuse|accused|sued|lawsuit|whistleblower|leak|leaked|"
    r"breach|failure|failed|violation|misconduct|investigation|subpoena|layoff|layoffs|"
    r"wrongful|fraud|deceptiv|scheming|sandbagging|unauthorized|sanction)\b",
    re.IGNORECASE,
)
PAYWALL_MARKERS = re.compile(
    r"(subscribe to continue reading|already a subscriber|sign in to read the full|"
    r"create a free account to continue|this article is for subscribers only)",
    re.IGNORECASE,
)
DISALLOWED_VISUAL_RE = re.compile(
    r"\b(gore|blood splatter|corpse|mutilat|weapon|gunshot|stabbing|dismember)\b",
    re.IGNORECASE,
)
STOPWORDS = {
    "a", "an", "the", "to", "of", "in", "on", "at", "for", "and", "or", "is", "are",
    "was", "were", "be", "been", "being", "by", "with", "as", "from", "into", "over",
    "after", "before", "about", "that", "this", "its", "it", "their", "they", "his",
    "her", "our", "your", "how", "why", "what", "who", "when", "where", "ai", "new",
    "says", "said", "just", "now", "more", "than", "could", "would", "will", "can",
    "may", "might", "company", "report", "news", "year", "years", "own",
}


class _CleanTextExtractor(HTMLParser):
    """Strip script/style/nav/footer/noscript and extract prose + metadata dates."""

    _SKIP_TAGS = {"script", "style", "nav", "footer", "noscript", "svg", "iframe"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self._in_ld_json = False
        self._chunks: list[str] = []
        self._ld_chunks: list[str] = []
        self.title = ""
        self.meta_dates: list[str] = []
        self.time_dates: list[str] = []
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t == "script" and "ld+json" in attr_map.get("type", "").lower():
            self._in_ld_json = True
            self._ld_chunks.append("")
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
        elif t == "title":
            self._in_title = True
        elif t == "meta":
            key = (attr_map.get("property") or attr_map.get("name") or "").lower()
            if key in {
                "article:published_time",
                "og:updated_time",
                "publishdate",
                "pubdate",
                "date",
                "dc.date",
                "dc.date.issued",
                "sailthru.date",
            } and attr_map.get("content"):
                self.meta_dates.append(attr_map["content"].strip())
        elif t == "time":
            dt = attr_map.get("datetime", "").strip()
            if dt:
                self.time_dates.append(dt)
        elif t == "a" and self._skip_depth == 0:
            href = attr_map.get("href", "").strip()
            if href.startswith(("http://", "https://")):
                self.links.append(href)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "script" and self._in_ld_json:
            self._in_ld_json = False
        if t in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif t == "title":
            self._in_title = False
        elif t in {"p", "div", "br", "li", "h1", "h2", "h3", "article", "section"} and self._skip_depth == 0:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_ld_json and self._ld_chunks:
            self._ld_chunks[-1] += data
        if self._in_title:
            self.title += data
        if self._skip_depth == 0:
            txt = data.strip()
            if txt:
                self._chunks.append(txt)

    def get_text(self) -> str:
        raw = " ".join(self._chunks)
        raw = re.sub(r"[ \t\r\f\v]+", " ", raw)
        raw = re.sub(r"\n\s*", "\n", raw)
        return raw.strip()

    def get_ld_json_dates(self) -> list[str]:
        found: list[str] = []
        for blob in self._ld_chunks:
            for m in re.finditer(r'"datePublished"\s*:\s*"([^"]+)"', blob):
                found.append(m.group(1).strip())
        return found


@dataclasses.dataclass
class FeedItem:
    title: str
    url: str
    publisher: str
    source_tier: str  # "primary" | "independent_reporting" | "discovery_only"
    tier_code: str    # "1A" | "1B" | "1C" | "2A" | "2B"
    summary: str = ""
    published_raw: str = ""
    event_date_hint: str = ""
    is_sec: bool = False


@dataclasses.dataclass
class FetchResult:
    url: str
    canonical_url: str
    status: int
    via: str  # "jina" | "direct" | "blocked" | "error"
    text: str
    title: str
    pub_dates: list[str]
    links: list[str]
    error: str = ""
    paywalled: bool = False


@dataclasses.dataclass
class DoneEntry:
    raw: str
    run_date_ist: str | None
    event_date_ist: str | None
    fingerprint: str | None
    url: str | None
    title: str


def now_ist() -> datetime:
    return datetime.now(IST)


def load_catalog(path: Path = DEFAULT_CATALOG_PATH) -> dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def normalize_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        return ""
    parsed = urllib.parse.urlparse(url)
    scheme = parsed.scheme.lower() or "https"
    netloc = parsed.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    query_pairs = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
        if not k.lower().startswith(("utm_", "ref", "fbclid", "gclid", "mc_"))
    ]
    path = parsed.path.rstrip("/") or "/"
    return urllib.parse.urlunparse((scheme, netloc, path, "", urllib.parse.urlencode(query_pairs), ""))


def extract_domain(url: str) -> str:
    try:
        host = urllib.parse.urlparse(url).netloc.lower()
    except ValueError:
        return ""
    if host.startswith("www."):
        host = host[4:]
    return host


def is_blocklisted_domain(url: str, blocklist: list[str]) -> bool:
    host = extract_domain(url)
    if not host:
        return True
    for bad in blocklist:
        b = bad.lower().lstrip(".")
        if host == b or host.endswith("." + b):
            return True
    return False


def parse_to_ist(date_str: str | None) -> datetime | None:
    """Parse ISO-8601, RFC-2822, GDELT YYYYMMDDTHHMMSSZ, or YYYY-MM-DD into IST datetime."""
    if not date_str:
        return None
    s = date_str.strip()
    if not s:
        return None

    # YYYY-MM-DD exact date
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), 12, 0, tzinfo=IST)

    # GDELT compact format: 20261224T153000Z or 20261224153000
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})T?(\d{2})(\d{2})(\d{2})Z?", s)
    if m:
        return datetime(
            int(m.group(1)), int(m.group(2)), int(m.group(3)),
            int(m.group(4)), int(m.group(5)), int(m.group(6)),
            tzinfo=timezone.utc,
        ).astimezone(IST)

    # ISO-8601 (handles Z and offsets)
    iso = s[:-1] + "+00:00" if s.endswith("Z") else s
    try:
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(IST)
    except ValueError:
        pass

    # RFC-2822 (RSS pubDate)
    try:
        dt = email.utils.parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(IST)
    except (TypeError, ValueError, IndexError):
        pass

    # Human date like "December 24, 2026" or "Dec 24, 2026"
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y"):
        try:
            dt = datetime.strptime(s, fmt).replace(hour=12, tzinfo=IST)
            return dt
        except ValueError:
            continue

    return None


def fmt_ist_date(dt: datetime | None) -> str:
    if dt is None:
        return ""
    return dt.astimezone(IST).strftime("%Y-%m-%d")


_MONTH_PAT = (
    r"(?:January|February|March|April|May|June|July|August|September|October|"
    r"November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)"
)
_EXPLICIT_EVENT_RE = re.compile(
    rf"\b(?:on|dated|filed(?:\s+on)?|published(?:\s+on)?|released(?:\s+on)?|"
    rf"disclosed(?:\s+on)?|announced(?:\s+on)?|spoke(?:\s+on)?|speaking(?:\s+on)?|"
    rf"interview(?:ed)?(?:\s+on)?|transcript(?:\s+from)?|event(?:\s+date)?\s*:)\s+"
    rf"({_MONTH_PAT}\.?\s+\d{{1,2}},?\s+\d{{4}}|\d{{4}}-\d{{2}}-\d{{2}})",
    re.IGNORECASE,
)
_ARCHIVE_YEAR_RE = re.compile(
    r"\b(?:in|from|back in|during|since)\s+(201\d|202[0-5])\b",
    re.IGNORECASE,
)
_NEW_DEV_RE = re.compile(
    r"\b(unsealed|new filing|amended complaint|court ruling|judge ruled|appeals court|"
    r"company responded|issued a response|follow-up audit|new disclosure|updated report|"
    r"newly released|confirmed today|announced today|filed today|yesterday filed|"
    r"new development|reversed its decision)\b",
    re.IGNORECASE,
)


def extract_event_and_pub_dates(
    text: str,
    pub_candidates: list[str],
    fallback_pub: str = "",
    explicit_event_hint: str = "",
    source_tier: str = "independent_reporting",
    ref_now_ist: datetime | None = None,
) -> tuple[datetime | None, datetime | None, bool, str]:
    """Return (event_dt_ist, pub_dt_ist, has_new_dev_exception, note).

    Strictly separates article_publication_date_ist from event_or_disclosure_date_ist.
    """
    ref_now = ref_now_ist or now_ist()
    pub_dt: datetime | None = None
    for cand in [*pub_candidates, fallback_pub]:
        parsed = parse_to_ist(cand)
        if parsed is not None:
            pub_dt = parsed
            break

    event_dt: datetime | None = parse_to_ist(explicit_event_hint) if explicit_event_hint else None
    note = ""
    has_new_dev = False

    if event_dt is None and text:
        # Look for explicit dated event/filing/statement mentions in prose
        matches = _EXPLICIT_EVENT_RE.findall(text[:4000])
        parsed_events = []
        for raw_date in matches:
            cleaned = raw_date.replace("Sept ", "Sep ").replace(".", "").replace("  ", " ")
            dt = parse_to_ist(cleaned)
            if dt is not None and dt <= ref_now + timedelta(days=1):
                parsed_events.append(dt)
        if parsed_events:
            # Prefer a recent event mention only if new-development language accompanies it,
            # otherwise take the primary (earliest explicit) dated event mentioned in the lead.
            lead_has_new = bool(_NEW_DEV_RE.search(text[:2500]))
            newest = max(parsed_events)
            oldest = min(parsed_events)
            if lead_has_new and pub_dt and (ref_now - newest) <= timedelta(days=7) and (newest - oldest) > timedelta(days=7):
                event_dt = newest
                has_new_dev = True
                note = f"New development dated {fmt_ist_date(newest)} IST (background context from {fmt_ist_date(oldest)} IST)."
            else:
                event_dt = oldest
                if pub_dt and (pub_dt - oldest) > timedelta(days=7):
                    note = f"Article published {fmt_ist_date(pub_dt)} IST references earlier event dated {fmt_ist_date(oldest)} IST."

    # Primary disclosures (official blog, arXiv, SEC/FTC/DOJ) generally occur on publication date
    if event_dt is None and pub_dt is not None:
        if source_tier == "primary":
            event_dt = pub_dt
            note = "Primary artifact disclosure date matches official publication timestamp."
        else:
            # Check if prose references a past year without new development language
            if text and _ARCHIVE_YEAR_RE.search(text[:1500]) and not _NEW_DEV_RE.search(text[:1500]):
                m = _ARCHIVE_YEAR_RE.search(text[:1500])
                event_dt = datetime(int(m.group(1)), 1, 1, 12, 0, tzinfo=IST)
                note = f"Retrospective report referencing {m.group(1)} without verified new development."
            else:
                event_dt = pub_dt
                note = "No earlier event date found in inspected lead; defaulted to article publication date."

    return event_dt, pub_dt, has_new_dev, note


def is_within_rolling_7d_ist(event_dt: datetime | None, ref_now_ist: datetime) -> bool:
    if event_dt is None:
        return False
    ev = event_dt.astimezone(IST)
    window_start = ref_now_ist.astimezone(IST) - timedelta(days=7)
    return window_start <= ev <= ref_now_ist.astimezone(IST) + timedelta(hours=12)


def normalize_quote_text(s: str) -> str:
    s = html.unescape(s or "")
    s = s.replace("\u201c", '"').replace("\u201d", '"').replace("\u2018", "'").replace("\u2019", "'")
    s = s.replace("\u2014", " ").replace("\u2013", " ").replace("\u00a0", " ")
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def extract_quoted_phrases(text: str, min_words: int = 3) -> list[str]:
    norm = normalize_quote_text(text)
    quotes = re.findall(r'"([^"]+)"', norm)
    return [q.strip() for q in quotes if len(q.strip().split()) >= min_words]


def verify_verbatim_quotes(
    candidate_text: str,
    inspected_texts: list[str],
    min_words: int = 3,
) -> tuple[bool, list[dict[str, Any]], list[str]]:
    """Verify every >=3-word quoted string appears verbatim in at least one inspected source."""
    corpus = [normalize_quote_text(t).lower() for t in inspected_texts if t]
    quotes = extract_quoted_phrases(candidate_text, min_words=min_words)
    verified: list[dict[str, Any]] = []
    failed: list[str] = []
    for q in quotes:
        ql = normalize_quote_text(q).lower()
        ok = any(ql in doc for doc in corpus)
        verified.append({"quote": q, "verified": ok})
        if not ok:
            failed.append(q)
    return len(failed) == 0, verified, failed


def tokenize_text(s: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", (s or "").lower())
    return {w for w in words if len(w) >= 3 and w not in STOPWORDS}


def compute_story_fingerprint(actors: list[str], title: str, event_date_ist: str) -> str:
    actor_key = ",".join(sorted({a.lower().strip() for a in actors if a.strip()})) or "unknown"
    noun_tokens = sorted(tokenize_text(title))[:6]
    raw = f"{actor_key}|{'-'.join(noun_tokens)}|{event_date_ist}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _split_legacy_concat_lines(raw_text: str) -> list[str]:
    cleaned = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    # Fix missing newline like `...seconds?2026-12-06 | ...`
    cleaned = LEGACY_CONCAT_RE.sub(r"\1\n\2", cleaned)
    return [line.strip() for line in cleaned.split("\n") if line.strip()]


def load_done_history(path: Path) -> list[DoneEntry]:
    if not path.exists():
        return []
    raw = path.read_text(encoding="utf-8", errors="replace")
    entries: list[DoneEntry] = []
    for line in _split_legacy_concat_lines(raw):
        parts = [p.strip() for p in line.split(" | ")]
        if len(parts) >= 5 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", parts[0]) and parts[1].startswith("event:"):
            run_date = parts[0]
            event_date = parts[1][len("event:"):].strip() or None
            fp = parts[2][len("fp:"):].strip() if parts[2].startswith("fp:") else None
            url = normalize_url(parts[3][len("url:"):].strip()) if parts[3].startswith("url:") else None
            title = " | ".join(parts[4:]).strip()
            entries.append(DoneEntry(line, run_date, event_date, fp, url, title))
        elif len(parts) >= 2 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", parts[0]):
            entries.append(DoneEntry(line, parts[0], None, None, None, " | ".join(parts[1:]).strip()))
        else:
            entries.append(DoneEntry(line, None, None, None, None, line))
    return entries


def jaccard_overlap(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def is_duplicate_story(
    title: str,
    actors: list[str],
    event_date_ist: str,
    primary_url: str,
    all_urls: list[str],
    fingerprint: str,
    history: list[DoneEntry],
    new_development_verified: bool = False,
    new_development_summary: str = "",
) -> tuple[bool, str]:
    """Check candidate against last 30 done entries (plus any URL/fingerprint match).

    Allows repeat-cluster override ONLY when a distinct new primary URL and a newer
    <7d IST event date (using run_date_ist fallback for legacy entries) are verified.
    """
    cand_norm_urls = {normalize_url(u) for u in [primary_url, *all_urls] if u}
    cand_tokens = tokenize_text(title + " " + " ".join(actors))
    recent = history[-30:] if len(history) > 30 else history

    for prev in recent:
        prev_tokens = tokenize_text(prev.title)
        prev_url = normalize_url(prev.url or "")
        fp_match = bool(prev.fingerprint and prev.fingerprint == fingerprint)
        url_match = bool(prev_url and prev_url in cand_norm_urls)
        tok_sim = jaccard_overlap(cand_tokens, prev_tokens)
        seq_sim = SequenceMatcher(None, title.lower().strip(), prev.title.lower().strip()).ratio()
        if fp_match or url_match or tok_sim >= 0.55 or seq_sim >= 0.72:
            # Evaluate new-development exception
            prev_date = prev.event_date_ist or prev.run_date_ist
            has_distinct_url = bool(primary_url and normalize_url(primary_url) != prev_url)
            date_ok = (prev_date is None and bool(event_date_ist)) or (
                prev_date is not None and bool(event_date_ist) and event_date_ist >= prev_date
            )
            if (
                new_development_verified
                and new_development_summary.strip()
                and has_distinct_url
                and not url_match
                and not fp_match
                and date_ok
            ):
                return False, f"New-development override against prior entry: {prev.title}"
            return True, f"Duplicate of done.txt entry: {prev.title}"
    return False, ""


class SourceFetcher:
    """Reader-first fetcher using https://r.jina.ai/{target_url} with direct HTTP fallback."""

    def __init__(
        self,
        catalog: dict[str, Any],
        timeout: int = FETCH_TIMEOUT_SEC,
        max_bytes: int = MAX_FETCH_BYTES,
        opener: Callable[..., Any] | None = None,
        reader_template: str | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.catalog = catalog
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.opener = opener or urllib.request.urlopen
        self.reader_template = reader_template or catalog.get(
            "reader_proxy_template", "https://r.jina.ai/{target_url}"
        )
        self.sec_user_agent = catalog.get(
            "sec_user_agent", "opencode-gen-automation/1.0 (investigative-news-pipeline@example.com)"
        )
        self.sec_interval = float(catalog.get("sec_min_interval_seconds", 0.25))
        self._last_sec_ts = 0.0
        self._sleep = sleep_fn
        # Endpoint-scoped backoff: never poison an entire domain for one blocked URL
        self._blocked_endpoints: dict[str, FetchResult] = {}
        self._cache: dict[str, FetchResult] = {}

    def _http_get(self, url: str, user_agent: str, accept: str = "text/html,application/xml,application/json;q=0.9,*/*;q=0.8") -> tuple[int, str, str]:
        if "sec.gov" in extract_domain(url):
            elapsed = time.monotonic() - self._last_sec_ts
            if elapsed < self.sec_interval:
                self._sleep(self.sec_interval - elapsed)
            self._last_sec_ts = time.monotonic()
            user_agent = self.sec_user_agent

        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": user_agent,
                "Accept": accept,
            },
        )
        with self.opener(req, timeout=self.timeout) as resp:
            status = getattr(resp, "status", None) or resp.getcode() or 200
            final_url = resp.geturl() if hasattr(resp, "geturl") else url
            raw = resp.read(self.max_bytes)
            charset = "utf-8"
            headers = getattr(resp, "headers", None)
            if headers is not None and hasattr(headers, "get_content_charset"):
                charset = headers.get_content_charset() or "utf-8"
            return int(status), final_url, raw.decode(charset, errors="replace")

    def fetch_raw(self, url: str, accept: str = "*/*") -> tuple[int, str, str, str]:
        """Raw feed/API fetch (RSS/Atom/JSON) with endpoint-scoped no-retry on 401/403/429."""
        norm = normalize_url(url)
        if norm in self._blocked_endpoints:
            prev = self._blocked_endpoints[norm]
            return prev.status, prev.canonical_url, "", prev.error
        try:
            st, final_url, body = self._http_get(
                url,
                user_agent="opencode-gen-automation/1.0 (+https://github.com)",
                accept=accept,
            )
            return st, final_url, body, ""
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 429):
                self._blocked_endpoints[norm] = FetchResult(
                    url=url, canonical_url=norm, status=e.code, via="blocked",
                    text="", title="", pub_dates=[], links=[], error=f"HTTP {e.code}",
                )
            return e.code, url, "", f"HTTP {e.code}"
        except Exception as e:
            return 0, url, "", str(e)

    def _parse_jina_markdown(self, md: str) -> tuple[str, list[str], str, list[str]]:
        title = ""
        pub_dates: list[str] = []
        links = re.findall(r"https?://[^\s\)\]>\"']+", md)
        m_title = re.search(r"^Title:\s*(.+)$", md, re.MULTILINE)
        if m_title:
            title = m_title.group(1).strip()
        m_pub = re.search(r"^Published Time:\s*(.+)$", md, re.MULTILINE)
        if m_pub:
            pub_dates.append(m_pub.group(1).strip())
        # Body usually follows "Markdown Content:"
        if "Markdown Content:" in md:
            body = md.split("Markdown Content:", 1)[1].strip()
        else:
            body = md.strip()
        return title, pub_dates, body, links[:40]

    def fetch_and_inspect(self, url: str) -> FetchResult:
        """Fetch target URL via https://r.jina.ai/{target_url} first, then direct HTTP fallback once."""
        norm = normalize_url(url)
        if norm in self._cache:
            return self._cache[norm]
        if norm in self._blocked_endpoints:
            return self._blocked_endpoints[norm]

        # Attempt 1: r.jina.ai reader endpoint
        jina_url = self.reader_template.format(target_url=url)
        jina_err = ""
        try:
            st, _final, body = self._http_get(
                jina_url,
                user_agent="opencode-gen-automation/1.0 (+https://github.com)",
                accept="text/plain,text/markdown;q=0.9,*/*;q=0.8",
            )
            if 200 <= st < 300 and len(body.strip()) >= MIN_PROSE_CHARS and not PAYWALL_MARKERS.search(body[:2000]):
                title, pub_dates, prose, links = self._parse_jina_markdown(body)
                if len(prose) >= MIN_PROSE_CHARS and "Attention Required!" not in prose[:500]:
                    res = FetchResult(
                        url=url, canonical_url=norm, status=st, via="jina",
                        text=prose, title=title, pub_dates=pub_dates, links=links,
                    )
                    self._cache[norm] = res
                    return res
                jina_err = "r.jina.ai returned insufficient or blocked content"
            else:
                jina_err = f"r.jina.ai HTTP {st} or paywall/short body"
        except Exception as e:
            jina_err = f"r.jina.ai error: {e}"

        # Attempt 2: Normal direct HTTP GET fallback once (never retried on 401/403/429)
        try:
            st, final_url, body = self._http_get(
                url,
                user_agent="Mozilla/5.0 (compatible; opencode-gen-automation/1.0)",
            )
            canon = normalize_url(final_url)
            if st in (401, 403, 429):
                res = FetchResult(
                    url=url, canonical_url=canon, status=st, via="blocked",
                    text="", title="", pub_dates=[], links=[],
                    error=f"{jina_err}; direct fallback HTTP {st}",
                )
                self._blocked_endpoints[norm] = res
                self._cache[norm] = res
                return res
            parser = _CleanTextExtractor()
            parser.feed(body)
            prose = parser.get_text()
            pub_dates = [*parser.get_ld_json_dates(), *parser.meta_dates, *parser.time_dates]
            paywalled = bool(PAYWALL_MARKERS.search(prose[:2000])) or len(prose) < MIN_PROSE_CHARS
            res = FetchResult(
                url=url, canonical_url=canon, status=st, via="direct",
                text=prose, title=parser.title.strip(), pub_dates=pub_dates,
                links=parser.links[:40], paywalled=paywalled,
                error=jina_err if paywalled else "",
            )
            self._cache[norm] = res
            return res
        except urllib.error.HTTPError as e:
            res = FetchResult(
                url=url, canonical_url=norm, status=e.code, via="blocked" if e.code in (401, 403, 429) else "error",
                text="", title="", pub_dates=[], links=[],
                error=f"{jina_err}; direct fallback HTTP {e.code}",
            )
            if e.code in (401, 403, 429):
                self._blocked_endpoints[norm] = res
            self._cache[norm] = res
            return res
        except Exception as e:
            res = FetchResult(
                url=url, canonical_url=norm, status=0, via="error",
                text="", title="", pub_dates=[], links=[],
                error=f"{jina_err}; direct fallback error: {e}",
            )
            self._cache[norm] = res
            return res


def _xml_text(el: ET.Element | None, *names: str) -> str:
    if el is None:
        return ""
    for child in el:
        local = child.tag.split("}")[-1].lower()
        if local in names:
            if child.text and child.text.strip():
                return child.text.strip()
            href = child.attrib.get("href", "").strip()
            if href:
                return href
    return ""


def parse_rss_or_atom(xml_body: str, feed_cfg: dict[str, Any]) -> list[FeedItem]:
    items: list[FeedItem] = []
    try:
        root = ET.fromstring(xml_body)
    except ET.ParseError:
        return items
    for el in root.iter():
        local = el.tag.split("}")[-1].lower()
        if local not in ("item", "entry"):
            continue
        title = html.unescape(_xml_text(el, "title"))
        link = _xml_text(el, "link", "id")
        if not link.startswith(("http://", "https://")):
            for child in el:
                if child.tag.split("}")[-1].lower() == "link" and child.attrib.get("href", "").startswith("http"):
                    link = child.attrib["href"]
                    break
        summary = html.unescape(re.sub(r"<[^>]+>", " ", _xml_text(el, "description", "summary", "content")))
        pub = _xml_text(el, "pubdate", "published", "updated", "date")
        if title and link.startswith("http"):
            items.append(
                FeedItem(
                    title=re.sub(r"\s+", " ", title).strip(),
                    url=link.strip(),
                    publisher=feed_cfg.get("publisher", ""),
                    source_tier=feed_cfg.get("source_tier", "independent_reporting"),
                    tier_code=feed_cfg.get("tier", "2A"),
                    summary=re.sub(r"\s+", " ", summary).strip()[:600],
                    published_raw=pub,
                    is_sec=bool(feed_cfg.get("is_sec", False)),
                )
            )
    return items


def parse_gdelt_json(body: str, feed_cfg: dict[str, Any]) -> list[FeedItem]:
    items: list[FeedItem] = []
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return items
    for art in data.get("articles") or []:
        url = (art.get("url") or "").strip()
        title = (art.get("title") or "").strip()
        if url.startswith("http") and title:
            items.append(
                FeedItem(
                    title=title,
                    url=url,
                    publisher=art.get("domain") or feed_cfg.get("publisher", "GDELT"),
                    source_tier="discovery_only",
                    tier_code="2B",
                    published_raw=art.get("seendate") or "",
                )
            )
    return items


def parse_hn_algolia_json(body: str, feed_cfg: dict[str, Any]) -> list[FeedItem]:
    items: list[FeedItem] = []
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return items
    for hit in data.get("hits") or []:
        url = (hit.get("url") or "").strip()
        title = (hit.get("title") or "").strip()
        if url.startswith("http") and title:
            items.append(
                FeedItem(
                    title=title,
                    url=url,
                    publisher=extract_domain(url) or "Hacker News",
                    source_tier="discovery_only",
                    tier_code="2B",
                    published_raw=hit.get("created_at") or "",
                )
            )
    return items


def parse_html_index(body: str, feed_cfg: dict[str, Any]) -> list[FeedItem]:
    items: list[FeedItem] = []
    base = feed_cfg.get("url", "")
    seen: set[str] = set()
    for m in re.finditer(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', body, re.IGNORECASE | re.DOTALL):
        href = urllib.parse.urljoin(base, m.group(1).strip())
        text = html.unescape(re.sub(r"<[^>]+>", " ", m.group(2)))
        text = re.sub(r"\s+", " ", text).strip()
        if not href.startswith("http") or href in seen or len(text) < 25 or len(text) > 180:
            continue
        if extract_domain(href) != extract_domain(base):
            continue
        seen.add(href)
        items.append(
            FeedItem(
                title=text,
                url=href,
                publisher=feed_cfg.get("publisher", ""),
                source_tier=feed_cfg.get("source_tier", "primary"),
                tier_code=feed_cfg.get("tier", "1A"),
            )
        )
        if len(items) >= 15:
            break
    return items


def ingest_feeds(catalog: dict[str, Any], fetcher: SourceFetcher, ref_now_ist: datetime) -> list[FeedItem]:
    blocklist = catalog.get("blocklist_domains", [])
    collected: list[FeedItem] = []
    seen_urls: set[str] = set()

    enforce_freshness = bool(catalog.get("enforce_freshness_window", False))
    for feed in catalog.get("feeds", []):
        fmt = feed.get("format", "rss")
        url = feed.get("url", "")
        if not url:
            continue
        if fmt == "hn_algolia_json" and enforce_freshness:
            cutoff_ts = int((ref_now_ist - timedelta(days=7)).timestamp())
            url = f"{url}&numericFilters=created_at_i>{cutoff_ts}"

        st, _final, body, err = fetcher.fetch_raw(url)
        if st < 200 or st >= 300 or not body:
            print(f"[feed] skip {feed.get('id')}: {err or f'HTTP {st}'}", file=sys.stderr)
            continue

        if fmt in ("rss", "atom"):
            parsed = parse_rss_or_atom(body, feed)
        elif fmt == "gdelt_json":
            parsed = parse_gdelt_json(body, feed)
        elif fmt == "hn_algolia_json":
            parsed = parse_hn_algolia_json(body, feed)
        elif fmt == "html_index":
            parsed = parse_html_index(body, feed)
        else:
            parsed = []

        for item in parsed:
            norm = normalize_url(item.url)
            if not norm or norm in seen_urls or is_blocklisted_domain(item.url, blocklist):
                continue
            seen_urls.add(norm)
            collected.append(item)
    return collected


def classify_categories_and_actors(text: str, catalog: dict[str, Any]) -> tuple[list[str], list[str]]:
    tl = (text or "").lower()
    cats: list[str] = []
    for code, cfg in (catalog.get("categories") or {}).items():
        if any(kw.lower() in tl for kw in cfg.get("keywords", [])):
            cats.append(code)
    actors: list[str] = []
    for actor in catalog.get("core_actors", []):
        if re.search(rf"\b{re.escape(actor.lower())}\b", tl):
            actors.append(actor)
    return cats, actors


def is_anti_trope(title: str, catalog: dict[str, Any]) -> bool:
    for pat in catalog.get("anti_trope_patterns", []):
        if re.search(pat, title or "", re.IGNORECASE):
            return True
    return False


def check_subject_response(
    headline: str,
    actors: list[str],
    inspected_texts: list[str],
    inspected_urls: list[str],
    ref_now_ist: datetime,
) -> dict[str, str]:
    combined = "\n".join(inspected_texts)
    if not ALLEGATION_KEYWORDS.search(headline + " " + combined[:3000]):
        return {
            "status": "not_applicable",
            "summary": "No allegation requiring subject right-of-reply detected in primary record.",
            "url": "",
        }
    resp_re = re.compile(
        r"([^.\n]{0,120}\b(?:spokesperson|responded|declined to comment|did not respond|"
        r"in a statement|denied|pushed back|said in response|replied)\b[^.\n]{0,200}\.)",
        re.IGNORECASE,
    )
    m = resp_re.search(combined)
    if m:
        return {
            "status": "verified_response",
            "summary": re.sub(r"\s+", " ", m.group(1)).strip()[:320],
            "url": inspected_urls[0] if inspected_urls else "",
        }
    return {
        "status": "unavailable",
        "summary": f"No official response found in inspected sources as of {fmt_ist_date(ref_now_ist)} IST.",
        "url": "",
    }


def compute_composite_score(scores: dict[str, float], catalog: dict[str, Any]) -> float:
    weights = catalog["scoring"]["weights"]
    total = sum(float(weights[k]) * float(scores.get(k, 0.0)) for k in weights)
    return round(total * 10.0, 2)


def passes_quality_gates(scores: dict[str, float], catalog: dict[str, Any]) -> tuple[bool, str]:
    floors = catalog["scoring"]["hard_floors"]
    for k, floor in floors.items():
        val = float(scores.get(k, 0.0))
        if val < float(floor):
            return False, f"criterion {k}={val} below floor {floor}"
    comp = compute_composite_score(scores, catalog)
    min_comp = float(catalog["scoring"]["composite_min"])
    if comp < min_comp:
        return False, f"composite={comp} below minimum {min_comp}"
    return True, ""


def validate_topic_dossier_item(
    topic: dict[str, Any],
    catalog: dict[str, Any],
    ref_now_ist: datetime,
    inspected_texts: list[str] | None = None,
) -> tuple[bool, list[str]]:
    """Deterministic validation of all A-H schema fields, dates, word count, quotes & style primitives."""
    enforce_freshness = bool(catalog.get("enforce_freshness_window", False))
    errs: list[str] = []
    if not (topic.get("A_story_title") or "").strip():
        errs.append("missing A_story_title")
    hooks = topic.get("B1_hooks") or {}
    req_hooks = ("surprising_revelation", "direct_contradiction", "unanswered_question")
    for hk in req_hooks:
        if not (hooks.get(hk) or "").strip():
            errs.append(f"missing B1_hooks.{hk}")
    chosen = topic.get("B2_chosen_hook") or {}
    if chosen.get("hook_type") not in req_hooks or not (chosen.get("text") or "").strip():
        errs.append("invalid B2_chosen_hook")
    elif chosen.get("text", "").strip() != hooks.get(chosen["hook_type"], "").strip():
        errs.append("B2_chosen_hook.text does not match B1_hooks")

    summary_c = (topic.get("C_what_actually_happened") or "").strip()
    wc = len(summary_c.split())
    if wc < 100 or wc > 150:
        errs.append(f"C_what_actually_happened word count {wc} outside [100, 150]")

    if not (topic.get("D_why_this_is_interesting") or "").strip():
        errs.append("missing D_why_this_is_interesting")
    if not (topic.get("E_central_curiosity") or "").strip():
        errs.append("missing E_central_curiosity")

    prog = topic.get("F_story_progression") or []
    if not isinstance(prog, list) or len(prog) != 5 or any(not str(x).strip() for x in prog):
        errs.append("F_story_progression must have exactly 5 non-empty steps")

    sources = topic.get("G_sources") or []
    if not isinstance(sources, list) or len(sources) < 2:
        errs.append("G_sources must contain at least 2 verified sources")
    else:
        for i, src in enumerate(sources):
            for field in ("title", "publisher", "url", "source_tier", "event_or_disclosure_date_ist", "article_publication_date_ist", "reliability_and_limitations"):
                if not (src.get(field) or "").strip():
                    errs.append(f"G_sources[{i}] missing {field}")
            ev_dt = parse_to_ist(src.get("event_or_disclosure_date_ist"))
            if enforce_freshness and i == 0 and not is_within_rolling_7d_ist(ev_dt, ref_now_ist):
                errs.append(f"G_sources[0] event_or_disclosure_date_ist outside 7d IST window")
            for qobj in src.get("verbatim_quotes_verified") or []:
                if not qobj.get("verified"):
                    errs.append(f"G_sources[{i}] contains unverified quote")

    if inspected_texts is not None:
        all_draft = "\n".join([
            topic.get("A_story_title", ""),
            chosen.get("text", ""),
            summary_c,
        ])
        ok_q, _v, failed_q = verify_verbatim_quotes(all_draft, inspected_texts)
        if not ok_q:
            errs.append(f"FAIL_UNVERIFIED_QUOTE: {failed_q}")

    visuals = (
        topic.get("H_tall_tale_visual_opportunities")
        or topic.get("H_night_file_visual_opportunities")
        or []
    )
    allowed_prims = set(
        catalog.get("tall_tale_primitives")
        or catalog.get("night_file_primitives")
        or []
    )
    if not isinstance(visuals, list) or len(visuals) != 5:
        errs.append("H visual opportunities must have exactly 5 entries")
    else:
        for i, vis in enumerate(visuals):
            concept = (vis.get("visual_concept") or "").strip()
            prims = vis.get("engine_primitives") or []
            if not concept:
                errs.append(f"H[{i}] missing visual_concept")
            if DISALLOWED_VISUAL_RE.search(concept):
                errs.append(f"H[{i}] contains disallowed visual element")
            if not prims or not any(any(ap in p for ap in allowed_prims) for p in prims):
                errs.append(f"H[{i}] lacks valid style engine primitives")

    return len(errs) == 0, errs


def cluster_items(items: list[FeedItem]) -> list[list[FeedItem]]:
    """Group FeedItems describing the same underlying story."""
    clusters: list[list[FeedItem]] = []
    for item in items:
        toks = tokenize_text(item.title)
        placed = False
        for cluster in clusters:
            rep = cluster[0]
            rep_toks = tokenize_text(rep.title)
            if (
                normalize_url(item.url) == normalize_url(rep.url)
                or jaccard_overlap(toks, rep_toks) >= 0.55
                or SequenceMatcher(None, item.title.lower(), rep.title.lower()).ratio() >= 0.72
            ):
                cluster.append(item)
                placed = True
                break
        if not placed:
            clusters.append([item])
    return clusters


def strip_thinking_tags(text: str) -> str:
    return re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL).strip()


def call_nvidia_json(prompt: str, api_key: str, model: str) -> dict[str, Any] | None:
    """Bounded NVIDIA NIM structured JSON call. Never falls back to Groq."""
    payload = {
        "model": model,
        "temperature": 0.2,
        "max_tokens": 4096,
        "max_completion_tokens": 4096,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are an upbeat, science-backed animal & pet behavior storyteller for TALL-TALE. "
                    "Use ONLY the provided verified source excerpts and dates. "
                    "NEVER invent statistics, studies, quotes, URLs, or dates. "
                    "Return valid JSON only."
                ),
            },
            {"role": "user", "content": prompt},
        ],
    }
    data = json.dumps(payload).encode("utf-8")
    for attempt in range(2):
        req = urllib.request.Request(
            NVIDIA_CHAT_URL,
            data=data,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "User-Agent": "opencode-gen-automation/1.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                body = json.load(resp)
            ch = (body.get("choices") or [{}])[0]
            content = strip_thinking_tags((ch.get("message") or {}).get("content") or "")
            if not content or ch.get("finish_reason") == "length":
                print(f"[nvidia] attempt {attempt+1}: empty or truncated response", file=sys.stderr)
                continue
            m = re.search(r"\{.*\}", content, re.DOTALL)
            if not m:
                print(f"[nvidia] attempt {attempt+1}: no JSON object in response", file=sys.stderr)
                continue
            return json.loads(m.group(0))
        except Exception as e:
            print(f"[nvidia] attempt {attempt+1} error: {e}", file=sys.stderr)
            time.sleep(2)
    return None


def _build_synthesis_prompt(candidate: dict[str, Any], ref_now_ist: datetime) -> str:
    excerpts = []
    for idx, src in enumerate(candidate["sources"][:4], 1):
        excerpts.append(
            f"Source {idx} ({src['source_tier']}):\n"
            f"Title: {src['title']}\n"
            f"Publisher: {src['publisher']}\n"
            f"URL: {src['url']}\n"
            f"Event Date IST: {src['event_or_disclosure_date_ist']}\n"
            f"Publication Date IST: {src['article_publication_date_ist']}\n"
            f"Excerpt:\n{src['excerpt'][:1800]}\n"
        )
    return (
        f"Today (Asia/Kolkata): {fmt_ist_date(ref_now_ist)}\n"
        f"Primary headline: {candidate['headline']}\n"
        f"Detected category: {candidate['category']}\n"
        f"Detected actors: {', '.join(candidate['actors'])}\n"
        f"Subject response status: {candidate['subject_response']}\n\n"
        + "\n---\n".join(excerpts)
        + "\n\nReturn ONE JSON object with exact keys:\n"
        "scores (object with 0-10 floats: freshness, evidence_strength, significance, surprise, novelty, curiosity_gap, visual_potential, audience_relevance),\n"
        "A_story_title (<=100 chars factual title),\n"
        "B1_hooks (object: surprising_revelation, direct_contradiction, unanswered_question),\n"
        "B2_chosen_hook (object: hook_type, text matching B1 exactly, rationale),\n"
        "C_what_actually_happened (EXACTLY 100 to 150 words; quote ONLY exact verbatim substrings from excerpts above),\n"
        "D_why_this_is_interesting,\n"
        "E_central_curiosity,\n"
        "F_story_progression (array of exactly 5 strings: Opening, Context, Revelation, Conflict, Payoff),\n"
        "G_reliability_notes (array of strings matching Source 1..N order describing reliability and limitations),\n"
        "H_tall_tale_visual_opportunities (array of exactly 5 objects: step_ref 1..5, visual_concept, engine_primitives using ONLY Toon, drawToon, PROPS, world.mainStreet, world.interior, world.meadow, snapshot, captionText, E.render, music: 'bounce')."
    )


def evaluate_candidate_cluster(
    cluster: list[FeedItem],
    catalog: dict[str, Any],
    fetcher: SourceFetcher,
    history: list[DoneEntry],
    ref_now_ist: datetime,
    audit_log: dict[str, int],
    api_key: str,
    model: str,
) -> dict[str, Any] | None:
    rep = cluster[0]
    if is_anti_trope(rep.title, catalog):
        audit_log["rejected_unverified_or_low_source"] += 1
        return None

    combined_seed = " ".join(it.title + " " + it.summary for it in cluster)
    cats, actors = classify_categories_and_actors(combined_seed, catalog)
    if not cats:
        audit_log["rejected_unverified_or_low_source"] += 1
        return None

    inspected_sources: list[dict[str, Any]] = []
    inspected_texts: list[str] = []
    inspected_urls: list[str] = []
    blocklist = catalog.get("blocklist_domains", [])

    # Prefer Tier-1 primary first, then Tier-2A independent reporting
    ordered = sorted(
        cluster,
        key=lambda x: {"primary": 0, "independent_reporting": 1, "discovery_only": 2}.get(x.source_tier, 3),
    )
    for item in ordered[:5]:
        if is_blocklisted_domain(item.url, blocklist):
            continue
        res = fetcher.fetch_and_inspect(item.url)
        if res.status < 200 or res.status >= 300 or res.paywalled or not res.text:
            continue
        eff_tier = "primary" if item.source_tier == "primary" else "independent_reporting"
        ev_dt, pub_dt, new_dev, date_note = extract_event_and_pub_dates(
            res.text, res.pub_dates, item.published_raw, item.event_date_hint,
            source_tier=eff_tier, ref_now_ist=ref_now_ist,
        )
        if bool(catalog.get("enforce_freshness_window", False)) and not is_within_rolling_7d_ist(ev_dt, ref_now_ist):
            audit_log["rejected_outside_7d"] += 1
            return None
        inspected_sources.append({
            "title": res.title or item.title,
            "publisher": item.publisher or extract_domain(res.canonical_url),
            "url": res.canonical_url,
            "source_tier": eff_tier,
            "event_or_disclosure_date_ist": fmt_ist_date(ev_dt),
            "article_publication_date_ist": fmt_ist_date(pub_dt or ev_dt),
            "excerpt": res.text[:2500],
            "new_dev": new_dev,
            "date_note": date_note,
        })
        inspected_texts.append(res.text)
        inspected_urls.append(res.canonical_url)

    if len(inspected_sources) < 2:
        audit_log["rejected_unverified_or_low_source"] += 1
        return None

    primary_src = inspected_sources[0]
    event_date_ist = primary_src["event_or_disclosure_date_ist"]
    fp = compute_story_fingerprint(actors, rep.title, event_date_ist)
    is_dup, _dup_reason = is_duplicate_story(
        rep.title, actors, event_date_ist, primary_src["url"], inspected_urls,
        fp, history,
        new_development_verified=bool(primary_src.get("new_dev")),
        new_development_summary=primary_src.get("date_note", ""),
    )
    if is_dup:
        audit_log["rejected_duplicate_done"] += 1
        return None

    subject_resp = check_subject_response(rep.title, actors, inspected_texts, inspected_urls, ref_now_ist)
    candidate_ctx = {
        "headline": rep.title,
        "category": cats[0],
        "actors": actors,
        "sources": inspected_sources,
        "subject_response": subject_resp,
    }

    if not api_key:
        audit_log["rejected_unverified_or_low_source"] += 1
        return None

    synth = call_nvidia_json(_build_synthesis_prompt(candidate_ctx, ref_now_ist), api_key, model)
    if not synth:
        audit_log["rejected_unverified_or_low_source"] += 1
        return None

    scores = synth.get("scores") or {}
    ok_scores, _score_reason = passes_quality_gates(scores, catalog)
    if not ok_scores:
        audit_log["rejected_below_threshold"] += 1
        return None

    rel_notes = synth.get("G_reliability_notes") or []
    draft_text = "\n".join([
        synth.get("A_story_title", ""),
        (synth.get("B2_chosen_hook") or {}).get("text", ""),
        synth.get("C_what_actually_happened", ""),
    ])
    ok_quotes, verified_quotes, _failed = verify_verbatim_quotes(draft_text, inspected_texts)
    if not ok_quotes:
        audit_log["rejected_unverified_or_low_source"] += 1
        return None

    g_sources = []
    for idx, src in enumerate(inspected_sources):
        note = rel_notes[idx] if idx < len(rel_notes) else (
            "Primary disclosure inspected directly; reflects organization statements."
            if src["source_tier"] == "primary"
            else "Independent reporting inspected directly; corroborates timeline and claims."
        )
        g_sources.append({
            "title": src["title"],
            "publisher": src["publisher"],
            "url": src["url"],
            "source_tier": src["source_tier"],
            "event_or_disclosure_date_ist": src["event_or_disclosure_date_ist"],
            "article_publication_date_ist": src["article_publication_date_ist"],
            "verbatim_quotes_verified": verified_quotes if idx == 0 else [],
            "reliability_and_limitations": str(note),
        })

    topic = {
        "category": cats[0],
        "actors": actors,
        "story_fingerprint": fp,
        "composite_score": compute_composite_score(scores, catalog),
        "scores": {k: round(float(scores.get(k, 0.0)), 2) for k in catalog["scoring"]["weights"]},
        "A_story_title": synth.get("A_story_title", "").strip(),
        "B1_hooks": synth.get("B1_hooks") or {},
        "B2_chosen_hook": synth.get("B2_chosen_hook") or {},
        "C_what_actually_happened": synth.get("C_what_actually_happened", "").strip(),
        "D_why_this_is_interesting": synth.get("D_why_this_is_interesting", "").strip(),
        "E_central_curiosity": synth.get("E_central_curiosity", "").strip(),
        "F_story_progression": synth.get("F_story_progression") or [],
        "G_sources": g_sources,
        "subject_response": subject_resp,
        "H_tall_tale_visual_opportunities": synth.get("H_tall_tale_visual_opportunities") or synth.get("H_night_file_visual_opportunities") or [],
    }
    valid_ok, valid_errs = validate_topic_dossier_item(topic, catalog, ref_now_ist, inspected_texts)
    if not valid_ok:
        print(f"[validate] rejected '{rep.title[:60]}': {valid_errs}", file=sys.stderr)
        audit_log["rejected_unverified_or_low_source"] += 1
        return None
    return topic


def audit_baseline_leads(
    leads_path: Path,
    catalog: dict[str, Any],
    fetcher: SourceFetcher,
    ref_now_ist: datetime,
) -> dict[str, Any]:
    """Independently verify and 7-day-IST-filter baseline editorial briefing leads."""
    data = json.loads(leads_path.read_text(encoding="utf-8"))
    leads = data.get("leads") if isinstance(data, dict) else data
    blocklist = catalog.get("blocklist_domains", [])
    results: list[dict[str, Any]] = []

    for idx, lead in enumerate(leads or [], 1):
        lead_id = lead.get("lead_id") or f"lead-{idx}"
        claim = (lead.get("headline_or_claim") or "").strip()
        actors = lead.get("actors") or []
        seed_url = (lead.get("seed_url") or "").strip()
        hint_date = (lead.get("claimed_date_hint") or "").strip()

        if is_anti_trope(claim, catalog) or (not actors and not seed_url):
            results.append({
                "lead_id": lead_id,
                "headline_or_claim": claim,
                "status": "REJECTED_UNVERIFIED_OR_TROPE",
                "reason": "Generic framing without named actor or primary source artifact.",
                "event_or_disclosure_date_ist": hint_date or None,
                "article_publication_date_ist": None,
            })
            continue

        if not seed_url:
            # Check claimed_date_hint if provided without a URL
            if hint_date:
                hdt = parse_to_ist(hint_date)
                if hdt is not None and not is_within_rolling_7d_ist(hdt, ref_now_ist):
                    gap = (ref_now_ist.date() - hdt.date()).days
                    results.append({
                        "lead_id": lead_id,
                        "headline_or_claim": claim,
                        "status": "REJECTED_OUTSIDE_7D_WINDOW",
                        "reason": f"Claimed event date {fmt_ist_date(hdt)} IST is {gap} days old (>7d window).",
                        "event_or_disclosure_date_ist": fmt_ist_date(hdt),
                        "article_publication_date_ist": None,
                    })
                    continue
            results.append({
                "lead_id": lead_id,
                "headline_or_claim": claim,
                "status": "REJECTED_UNVERIFIED_OR_TROPE",
                "reason": "No primary source URL supplied or verified within rolling 7-day IST window.",
                "event_or_disclosure_date_ist": hint_date or None,
                "article_publication_date_ist": None,
            })
            continue

        if is_blocklisted_domain(seed_url, blocklist):
            results.append({
                "lead_id": lead_id,
                "headline_or_claim": claim,
                "status": "REJECTED_UNVERIFIED_OR_TROPE",
                "reason": f"Seed URL domain is blocklisted: {extract_domain(seed_url)}",
                "event_or_disclosure_date_ist": None,
                "article_publication_date_ist": None,
            })
            continue

        res = fetcher.fetch_and_inspect(seed_url)
        if res.status < 200 or res.status >= 300 or not res.text:
            results.append({
                "lead_id": lead_id,
                "headline_or_claim": claim,
                "status": "REJECTED_UNVERIFIED_OR_TROPE",
                "reason": f"Source fetch failed ({res.error or f'HTTP {res.status}'}).",
                "event_or_disclosure_date_ist": None,
                "article_publication_date_ist": None,
            })
            continue

        ev_dt, pub_dt, new_dev, date_note = extract_event_and_pub_dates(
            res.text, res.pub_dates, "", hint_date,
            source_tier="primary" if any(k in extract_domain(res.canonical_url) for k in ("openai", "anthropic", "deepmind", "microsoft", "nvidia", "arxiv", "sec.gov", "ftc.gov", "justice.gov")) else "independent_reporting",
            ref_now_ist=ref_now_ist,
        )
        if not is_within_rolling_7d_ist(ev_dt, ref_now_ist):
            gap = (ref_now_ist.date() - ev_dt.date()).days if ev_dt else None
            results.append({
                "lead_id": lead_id,
                "headline_or_claim": claim,
                "status": "REJECTED_OUTSIDE_7D_WINDOW",
                "reason": date_note or f"Event date {fmt_ist_date(ev_dt)} IST is {gap} days old (>7d window).",
                "event_or_disclosure_date_ist": fmt_ist_date(ev_dt),
                "article_publication_date_ist": fmt_ist_date(pub_dt),
                "source_url": res.canonical_url,
            })
            continue

        ok_q, _v, failed_q = verify_verbatim_quotes(claim, [res.text])
        if not ok_q:
            results.append({
                "lead_id": lead_id,
                "headline_or_claim": claim,
                "status": "REJECTED_UNVERIFIED_OR_TROPE",
                "reason": f"FAIL_UNVERIFIED_QUOTE: {failed_q}",
                "event_or_disclosure_date_ist": fmt_ist_date(ev_dt),
                "article_publication_date_ist": fmt_ist_date(pub_dt),
                "source_url": res.canonical_url,
            })
            continue

        results.append({
            "lead_id": lead_id,
            "headline_or_claim": claim,
            "status": "ELIGIBLE_FOR_SCORING",
            "reason": date_note or "Passed primary inspection and rolling 7-day IST window.",
            "new_development_override": new_dev,
            "event_or_disclosure_date_ist": fmt_ist_date(ev_dt),
            "article_publication_date_ist": fmt_ist_date(pub_dt),
            "source_url": res.canonical_url,
        })

    return {
        "audited_at_ist": ref_now_ist.isoformat(),
        "window_start_ist": (ref_now_ist - timedelta(days=7)).isoformat(),
        "window_end_ist": ref_now_ist.isoformat(),
        "total_leads": len(results),
        "eligible_count": sum(1 for r in results if r["status"] == "ELIGIBLE_FOR_SCORING"),
        "rejected_count": sum(1 for r in results if r["status"] != "ELIGIBLE_FOR_SCORING"),
        "results": results,
    }


def render_dossier_markdown(dossier: dict[str, Any]) -> str:
    lines = [
        "# Animal & Pet Behavior Topic Dossier (TALL-TALE)",
        "",
        f"- **Generated (IST):** `{dossier['generated_at_ist']}`",
        f"- **Freshness mode:** {'Rolling 7-day window' if dossier.get('enforce_freshness_window') else 'Evergreen (no 7-day limit)'}",
        f"- **Candidate pool size:** {dossier['candidate_pool_size']}",
        f"- **Qualified / Selected:** {dossier['qualified_count']} / {dossier['selected_count']}",
    ]
    if dossier.get("halted_reason"):
        lines.append(f"- **Halted reason:** {dossier['halted_reason']}")
    lines.extend([
        f"- **Audit log:** `{json.dumps(dossier['audit_log'])}`",
        "",
    ])
    for t in dossier.get("topics", []):
        lines.extend([
            f"---",
            f"## Rank #{t['rank']} — {t['A_story_title']} (Score: {t['composite_score']})",
            f"- **Category:** `{t['category']}` | **Actors:** {', '.join(t.get('actors', []))} | **Fingerprint:** `{t['story_fingerprint']}`",
            "",
            "### B. Scroll-Stopping Hooks",
            f"- **Surprising revelation:** {t['B1_hooks'].get('surprising_revelation', '')}",
            f"- **Direct contradiction:** {t['B1_hooks'].get('direct_contradiction', '')}",
            f"- **Unanswered question:** {t['B1_hooks'].get('unanswered_question', '')}",
            f"- **Chosen ({t['B2_chosen_hook'].get('hook_type')}):** {t['B2_chosen_hook'].get('text', '')}",
            "",
            "### C. What Actually Happened",
            t["C_what_actually_happened"],
            "",
            "### D. Why This Is Interesting",
            t["D_why_this_is_interesting"],
            "",
            "### E. The Central Curiosity",
            t["E_central_curiosity"],
            "",
            "### F. Story Progression",
        ])
        for i, step in enumerate(t["F_story_progression"], 1):
            lines.append(f"{i}. {step}")
        lines.extend(["", "### G. Sources"])
        for src in t["G_sources"]:
            lines.append(
                f"- **[{src['title']}]({src['url']})** ({src['publisher']}, `{src['source_tier']}`) — "
                f"Event IST: `{src['event_or_disclosure_date_ist']}` | Pub IST: `{src['article_publication_date_ist']}`  "
                f"Limitations: {src['reliability_and_limitations']}"
            )
        resp = t.get("subject_response") or {}
        lines.extend([
            "",
            f"**Subject response (`{resp.get('status', '')}`):** {resp.get('summary', '')}",
            "",
            "### H. Visual Opportunities (TALL-TALE)",
        ])
        for vis in (t.get("H_tall_tale_visual_opportunities") or t.get("H_night_file_visual_opportunities") or []):
            prims = ", ".join(f"`{p}`" for p in vis.get("engine_primitives", []))
            lines.append(f"{vis.get('step_ref', '')}. {vis.get('visual_concept', '')} ({prims})")
        lines.append("")
    return "\n".join(lines)


def write_github_output(dossier: dict[str, Any]) -> None:
    out_path = os.environ.get("GITHUB_OUTPUT")
    if not out_path:
        return
    topics = dossier.get("topics") or []
    has_topic = len(topics) >= 1
    top = topics[0] if has_topic else {}
    primary_url = ((top.get("G_sources") or [{}])[0].get("url") or "") if has_topic else ""
    event_date = ((top.get("G_sources") or [{}])[0].get("event_or_disclosure_date_ist") or "") if has_topic else ""
    title = (top.get("A_story_title") or "").replace("\n", " ").replace("\r", " ")
    with open(out_path, "a", encoding="utf-8") as f:
        f.write(f"has_topic={'true' if has_topic else 'false'}\n")
        f.write(f"selected_count={dossier.get('selected_count', 0)}\n")
        f.write(f"topic_title={title}\n")
        f.write(f"event_date_ist={event_date}\n")
        f.write(f"story_fingerprint={top.get('story_fingerprint', '')}\n")
        f.write(f"primary_url={primary_url}\n")


def append_topics_to_queue(topics_path: Path, titles: list[str]) -> int:
    """Append qualifying unique topic titles (one per line) to topics.txt safely."""
    clean = [re.sub(r"\s+", " ", t).strip() for t in titles if t and t.strip()]
    if not clean:
        return 0
    needs_nl = False
    if topics_path.exists() and topics_path.stat().st_size > 0:
        raw = topics_path.read_bytes()
        needs_nl = not raw.endswith(b"\n")
    with topics_path.open("a", encoding="utf-8", newline="\n") as f:
        if needs_nl:
            f.write("\n")
        f.write("\n".join(clean) + "\n")
    return len(clean)


def count_pending_topics(topics_path: Path) -> list[str]:
    if not topics_path.exists():
        return []
    return [l.strip() for l in topics_path.read_text(encoding="utf-8", errors="replace").replace("\r", "").split("\n") if l.strip()]


def run_discovery(
    catalog: dict[str, Any],
    done_path: Path,
    api_key: str,
    model: str,
    ref_now_ist: datetime | None = None,
    fetcher: SourceFetcher | None = None,
    items_override: list[FeedItem] | None = None,
    topics_path: Path | None = None,
    max_selected_override: int | None = None,
) -> dict[str, Any]:
    ref_now = ref_now_ist or now_ist()
    window_start = ref_now - timedelta(days=7)
    fetcher = fetcher or SourceFetcher(catalog)
    history = load_done_history(done_path)
    if topics_path is not None and topics_path.exists():
        for pending_title in count_pending_topics(topics_path):
            history.append(DoneEntry(pending_title, None, None, None, None, pending_title))

    raw_items = items_override if items_override is not None else ingest_feeds(catalog, fetcher, ref_now)
    clusters = cluster_items(raw_items)
    target_max = int(max_selected_override if max_selected_override is not None else catalog["scoring"].get("max_selected", 5))
    pool_limit = max(int(catalog["scoring"].get("target_pool_max", 15)), target_max * 2)
    clusters = clusters[:pool_limit]

    audit_log = {
        "rejected_outside_7d": 0,
        "rejected_unverified_or_low_source": 0,
        "rejected_duplicate_done": 0,
        "rejected_below_threshold": 0,
    }
    qualified: list[dict[str, Any]] = []
    for cluster in clusters:
        topic = evaluate_candidate_cluster(
            cluster, catalog, fetcher, history, ref_now, audit_log, api_key, model
        )
        if topic is not None:
            qualified.append(topic)

    qualified.sort(key=lambda t: t["composite_score"], reverse=True)
    selected = qualified[:target_max]
    for rank, topic in enumerate(selected, 1):
        topic["rank"] = rank

    halted_reason = None
    if not selected:
        halted_reason = "No qualifying animal & pet behavior topics met the verification and quality thresholds."

    return {
        "schema_version": "2.0",
        "enforce_freshness_window": bool(catalog.get("enforce_freshness_window", False)),
        "generated_at_ist": ref_now.isoformat(),
        "window_start_ist": window_start.isoformat(),
        "window_end_ist": ref_now.isoformat(),
        "candidate_pool_size": len(clusters),
        "qualified_count": len(qualified),
        "selected_count": len(selected),
        "halted_reason": halted_reason,
        "audit_log": audit_log,
        "topics": selected,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Animal & Pet Behavior Topic Engine (TALL-TALE)")
    parser.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG_PATH)
    parser.add_argument("--done-file", type=Path, default=Path("done.txt"))
    parser.add_argument("--topics-file", type=Path, default=Path("topics.txt"))
    parser.add_argument("--append-topics", action="store_true", help="Append qualifying titles to --topics-file if below MIN_PENDING or --force")
    parser.add_argument("--min-pending", type=int, default=int(os.environ.get("MIN_PENDING") or 6))
    parser.add_argument("--count", type=int, default=int(os.environ.get("COUNT") or 5))
    parser.add_argument("--force", action="store_true", default=(os.environ.get("FORCE") or "false").lower() == "true")
    parser.add_argument("--out-json", type=Path, default=Path("work/topic_dossier.json"))
    parser.add_argument("--out-md", type=Path, default=Path("work/topic_dossier.md"))
    parser.add_argument("--audit-leads", type=Path, default=None, help="Audit JSON fixture of baseline leads")
    parser.add_argument("--dry-run", action="store_true", help="Do not fail if NVIDIA_API_KEY missing during offline audit")
    args = parser.parse_args(argv)

    catalog = load_catalog(args.catalog)
    ref_now = now_ist()
    fetcher = SourceFetcher(catalog)

    if args.audit_leads is not None:
        report = audit_baseline_leads(args.audit_leads, catalog, fetcher, ref_now)
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0

    if args.append_topics:
        pending = count_pending_topics(args.topics_file)
        print(f"pending={len(pending)} min_pending={args.min_pending} force={args.force}")
        if len(pending) >= args.min_pending and not args.force:
            print("Queue is healthy, skipping.")
            return 0

    api_key = os.environ.get("NVIDIA_API_KEY", "").strip()
    model = os.environ.get("OPENCODE_MODEL", "minimaxai/minimax-m3.1-flash").strip()
    if not api_key and not args.dry_run:
        print("::error::NVIDIA_API_KEY is missing", file=sys.stderr)
        return 1

    dossier = run_discovery(
        catalog,
        args.done_file,
        api_key,
        model,
        ref_now_ist=ref_now,
        fetcher=fetcher,
        topics_path=args.topics_file if args.append_topics else None,
        max_selected_override=args.count if args.append_topics else None,
    )
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_md.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(dossier, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    args.out_md.write_text(render_dossier_markdown(dossier), encoding="utf-8")
    write_github_output(dossier)

    if dossier["selected_count"] == 0:
        print(f"::notice::{dossier['halted_reason']}")
    else:
        print(f"Selected {dossier['selected_count']} topic(s). Rank #1: {dossier['topics'][0]['A_story_title']}")
        if args.append_topics and not args.dry_run:
            added = append_topics_to_queue(
                args.topics_file,
                [t["A_story_title"] for t in dossier["topics"]],
            )
            print(f"Appended {added} verified topic(s) to {args.topics_file}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
