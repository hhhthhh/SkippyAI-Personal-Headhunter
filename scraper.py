import html
import ipaddress
import json
import random
import re
import socket
import threading
import time
from datetime import datetime
from typing import Optional, List, Dict, Any, Tuple
from urllib.parse import urlparse, urlencode, urljoin

import requests
from requests.adapters import HTTPAdapter
import streamlit as st
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright, Page

from posting_guard import guard as run_posting_guard
from database import normalize_job_url, extract_linkedin_job_id as normalize_linkedin_job_id

LINKEDIN_SEARCH_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
LINKEDIN_DETAIL_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting"

FREEHIRE_BASE_URL = "https://freehire.me"
FREEHIRE_AGENT_SEARCH_PATH = "/api/v1/agent/jobs/search"
FREEHIRE_REGION_VALUES = (
    "global",
    "north_america",
    "latam",
    "eu",
    "uk",
    "mena",
    "africa",
    "apac",
    "cis",
    "none",
)

MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MB upper bound for scraped HTML/JSON payloads
MAX_ATS_JSON_BYTES = 10 * 1024 * 1024  # 10 MB upper bound for public ATS board JSON feeds
_BLOCKED_CONTENT_PREFIXES = (
    "application/octet-stream",
    "application/zip",
    "application/pdf",
    "image/",
    "video/",
    "audio/",
)

_SHARED_HTTP_SESSION: Optional[requests.Session] = None


def _get_http_session() -> requests.Session:
    """Returns a shared HTTP session with keep-alive connection pooling."""
    global _SHARED_HTTP_SESSION
    if _SHARED_HTTP_SESSION is None:
        session = requests.Session()
        adapter = HTTPAdapter(pool_connections=10, pool_maxsize=10)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        _SHARED_HTTP_SESSION = session
    return _SHARED_HTTP_SESSION


def _http_get(url: str, **kwargs) -> requests.Response:
    """Uses the pooled Session in production while honoring unittest.mock patches on requests.get."""
    if getattr(requests.get, "__module__", "") != "requests.api":
        return requests.get(url, **kwargs)
    return _get_http_session().get(url, **kwargs)


def _read_bounded_text(resp: requests.Response, max_bytes: int = MAX_RESPONSE_BYTES) -> str:
    """Reads at most `max_bytes` from a streamed HTTP response to prevent unbounded memory growth."""
    try:
        iter_fn = getattr(resp, "iter_content", None)
        if callable(iter_fn):
            chunks: list[bytes] = []
            total = 0
            for chunk in iter_fn(chunk_size=65536):
                if not chunk:
                    continue
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8", errors="replace")
                remaining = max_bytes - total
                if remaining <= 0:
                    break
                if len(chunk) > remaining:
                    chunks.append(chunk[:remaining])
                    total += remaining
                    break
                chunks.append(chunk)
                total += len(chunk)
            if chunks:
                encoding = getattr(resp, "encoding", None) or "utf-8"
                return b"".join(chunks).decode(encoding, errors="replace")
        raw_text = getattr(resp, "text", "") or ""
        return raw_text[:max_bytes]
    finally:
        close_fn = getattr(resp, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass


def _read_bounded_json(resp: requests.Response, max_bytes: int = MAX_ATS_JSON_BYTES) -> Any:
    """Decodes JSON from a streamed response up to `max_bytes` while staying compatible with mock responses."""
    raw_text = _read_bounded_text(resp, max_bytes)
    if isinstance(raw_text, str):
        return json.loads(raw_text)
    return resp.json()


_NAT64_PREFIX_1 = ipaddress.ip_network("64:ff9b::/96")
_NAT64_PREFIX_2 = ipaddress.ip_network("64:ff9b:1::/48")
_IPV4_TRANSLATED_PREFIX = ipaddress.ip_network("::ffff:0:0/96")

_DNS_SAFETY_CACHE: dict[tuple[str, bool], tuple[float, bool]] = {}
_DNS_CACHE_LOCK = threading.Lock()
_DNS_CACHE_TTL_SECONDS = 60.0
_DNS_CACHE_MAX_ENTRIES = 512


def clear_dns_cache() -> None:
    """Clears the short-TTL hostname DNS safety cache."""
    with _DNS_CACHE_LOCK:
        _DNS_SAFETY_CACHE.clear()


def _is_global_ip(ip_obj) -> bool:
    """Returns True iff IP (including mapped, NAT64, and IPv4-translated addresses) is globally routable."""
    if getattr(ip_obj, "ipv4_mapped", None) is not None:
        ip_obj = ip_obj.ipv4_mapped
    if isinstance(ip_obj, ipaddress.IPv6Address):
        for net in (_NAT64_PREFIX_1, _NAT64_PREFIX_2, _IPV4_TRANSLATED_PREFIX):
            if ip_obj in net:
                embedded_v4 = ipaddress.IPv4Address(int(ip_obj) & 0xFFFFFFFF)
                if not (
                    embedded_v4.is_global
                    and not embedded_v4.is_multicast
                    and not embedded_v4.is_private
                    and not embedded_v4.is_loopback
                    and not embedded_v4.is_link_local
                    and not embedded_v4.is_reserved
                    and not embedded_v4.is_unspecified
                ):
                    return False
    return bool(
        ip_obj.is_global
        and not ip_obj.is_multicast
        and not ip_obj.is_private
        and not ip_obj.is_loopback
        and not ip_obj.is_link_local
        and not ip_obj.is_reserved
        and not ip_obj.is_unspecified
    )


def is_safe_url(url: str, allow_unresolved: bool = False) -> bool:
    """
    Validates that a URL is a safe public HTTP or HTTPS URL.
    Blocks SSRF targets including loopback, local network, CGNAT/Tailscale,
    link-local (cloud metadata), NAT64/IPv4-translated ranges, backslash parser differentials,
    and non-HTTP schemes (file://, javascript:, data:, etc.).
    """
    if not url or not isinstance(url, str):
        return False

    raw = url.strip()
    if "\\" in raw or re.search(r"[\x00-\x20\x7f]", raw):
        return False

    try:
        parsed = urlparse(raw)
        if parsed.scheme.lower() not in ("http", "https"):
            return False

        hostname = parsed.hostname
        if not hostname:
            return False

        hostname_lower = hostname.rstrip(".").lower()
        if not hostname_lower:
            return False

        # Block localhost and local development aliases
        blocked_names = {
            "localhost", "localhost.localdomain", "broadcasthost",
            "metadata.google.internal", "instance-data"
        }
        if hostname_lower in blocked_names:
            return False

        if hostname_lower.endswith((".localhost", ".local", ".internal")):
            return False

        # Check if the hostname is a direct IP address
        try:
            ip = ipaddress.ip_address(hostname_lower)
            return _is_global_ip(ip)
        except ValueError:
            pass

        # For domain names, resolve to IP addresses (with short-TTL cache) and ensure all are globally routable
        cache_key = (hostname_lower, bool(allow_unresolved))
        now_mono = time.monotonic()
        with _DNS_CACHE_LOCK:
            cached = _DNS_SAFETY_CACHE.get(cache_key)
            if cached and cached[0] > now_mono:
                return cached[1]

        resolved_safe = True
        try:
            addr_info = socket.getaddrinfo(hostname_lower, None)
            if not addr_info:
                resolved_safe = False
            else:
                for item in addr_info:
                    ip = ipaddress.ip_address(item[4][0])
                    if not _is_global_ip(ip):
                        resolved_safe = False
                        break
        except (socket.gaierror, socket.herror, OSError):
            resolved_safe = bool(allow_unresolved and "." in hostname_lower)

        with _DNS_CACHE_LOCK:
            if len(_DNS_SAFETY_CACHE) >= _DNS_CACHE_MAX_ENTRIES:
                _DNS_SAFETY_CACHE.clear()
            _DNS_SAFETY_CACHE[cache_key] = (now_mono + _DNS_CACHE_TTL_SECONDS, resolved_safe)
        return resolved_safe
    except Exception:
        return False


_LINKEDIN_RATE_LOCK = threading.Lock()
_LINKEDIN_NEXT_ALLOWED_AT: float = 0.0
LINKEDIN_MIN_INTERVAL_SECONDS: float = 1.8
LINKEDIN_INTERVAL_JITTER_SECONDS: float = 0.9
LINKEDIN_429_BASE_COOLDOWN_SECONDS: float = 8.0
LINKEDIN_429_MAX_COOLDOWN_SECONDS: float = 45.0


def reset_linkedin_rate_limit_state() -> None:
    """Resets the shared LinkedIn guest rate-limiter state (primarily for tests)."""
    global _LINKEDIN_NEXT_ALLOWED_AT
    with _LINKEDIN_RATE_LOCK:
        _LINKEDIN_NEXT_ALLOWED_AT = 0.0


def _parse_retry_after_seconds(resp: Any) -> Optional[float]:
    """Parses a numeric Retry-After header from an HTTP response, clamped to [2, 60] seconds."""
    headers = getattr(resp, "headers", None)
    if not headers or not hasattr(headers, "get"):
        return None
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if not raw:
        return None
    try:
        secs = float(str(raw).strip())
        if secs > 0:
            return min(max(secs, 2.0), 60.0)
    except (ValueError, TypeError):
        pass
    return None


def _wait_for_linkedin_slot() -> None:
    """Enforces a shared minimum cooldown + jitter between LinkedIn guest requests."""
    global _LINKEDIN_NEXT_ALLOWED_AT
    with _LINKEDIN_RATE_LOCK:
        now = time.monotonic()
        scheduled = max(now, _LINKEDIN_NEXT_ALLOWED_AT)
        wait_s = scheduled - now
        jitter = random.uniform(0.0, LINKEDIN_INTERVAL_JITTER_SECONDS)
        _LINKEDIN_NEXT_ALLOWED_AT = scheduled + LINKEDIN_MIN_INTERVAL_SECONDS + jitter
    if wait_s > 0:
        time.sleep(wait_s)


def _extend_linkedin_cooldown(cooldown_seconds: float) -> None:
    """Pushes the shared LinkedIn cooldown window forward so all threads back off together."""
    global _LINKEDIN_NEXT_ALLOWED_AT
    with _LINKEDIN_RATE_LOCK:
        target = time.monotonic() + max(0.0, float(cooldown_seconds))
        if target > _LINKEDIN_NEXT_ALLOWED_AT:
            _LINKEDIN_NEXT_ALLOWED_AT = target


def _linkedin_guest_fetch(url: str, max_retries: int = 4) -> str:
    """Fetches HTML from LinkedIn's public jobs-guest endpoints with shared cooldown pacing and 429/5xx backoff."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.linkedin.com/jobs/search/",
    }
    rate_limit_delay = LINKEDIN_429_BASE_COOLDOWN_SECONDS
    server_err_delay = 1.0
    for attempt in range(max_retries + 1):
        _wait_for_linkedin_slot()
        resp = _http_get(url, headers=headers, timeout=(5, 12), stream=True)
        if resp.status_code == 404:
            if callable(getattr(resp, "close", None)):
                resp.close()
            return ""
        if resp.status_code == 429 or resp.status_code >= 500:
            status_code = resp.status_code
            retry_after = _parse_retry_after_seconds(resp) if status_code == 429 else None
            if callable(getattr(resp, "close", None)):
                resp.close()
            if status_code == 429:
                cooldown = (retry_after if retry_after is not None else rate_limit_delay) + random.uniform(0.5, 2.5)
                _extend_linkedin_cooldown(cooldown)
                rate_limit_delay = min(rate_limit_delay * 2, LINKEDIN_429_MAX_COOLDOWN_SECONDS)
            else:
                cooldown = server_err_delay + random.uniform(0.0, 0.5)
                _extend_linkedin_cooldown(cooldown)
                server_err_delay = min(server_err_delay * 2, 6.0)
            if attempt == max_retries:
                raise RuntimeError(f"LinkedIn guest endpoint rate-limited or unavailable (HTTP {status_code}).")
            continue
        resp.raise_for_status()
        return _read_bounded_text(resp, MAX_RESPONSE_BYTES)
    return ""


def _clean_inline_html(raw_html: str) -> str:
    if not raw_html:
        return ""
    stripped = re.sub(r"<[^>]+>", " ", raw_html)
    unescaped = html.unescape(stripped)
    return re.sub(r"\s+", " ", unescaped).strip()


def _extract_div_content(markup: str, class_name: str) -> Optional[str]:
    """Extracts the inner HTML of a <div> with `class_name`, tracking nested <div> depth."""
    escaped = re.escape(class_name)
    open_re = re.compile(rf'<div[^>]*class="[^"]*{escaped}[^"]*"[^>]*>', re.I)
    match = open_re.search(markup)
    if not match:
        return None

    i = match.end()
    depth = 1
    lower_markup = markup.lower()
    while depth > 0 and i < len(markup):
        next_open = lower_markup.find("<div", i)
        next_close = lower_markup.find("</div>", i)
        if next_close == -1:
            return None
        if next_open != -1 and next_open < next_close:
            depth += 1
            i = next_open + 4
        else:
            depth -= 1
            i = next_close + 6

    return markup[match.end():i - 6]


def parse_linkedin_guest_cards(raw_html: str) -> List[Dict[str, Any]]:
    """Parses LinkedIn jobs-guest search response HTML into a list of job card dicts."""
    if not raw_html:
        return []
    results: List[Dict[str, Any]] = []
    chunks = re.split(r'data-entity-urn="urn:li:jobPosting:', raw_html)[1:]

    for chunk in chunks:
        id_match = re.match(r"^(\d+)", chunk)
        if not id_match:
            continue
        job_id = id_match.group(1)

        link_match = re.search(r'class="base-card__full-link[^"]*"[^>]*href="([^"]+)"', chunk, re.I)
        url = html.unescape(link_match.group(1)).split("?")[0] if link_match else f"https://www.linkedin.com/jobs/view/{job_id}"

        title = None
        h3_match = re.search(r'class="base-search-card__title"[^>]*>([\s\S]*?)</h3>', chunk, re.I)
        if h3_match:
            title = _clean_inline_html(h3_match.group(1))
        if not title:
            sr_match = re.search(r'class="sr-only"[^>]*>([\s\S]*?)</span>', chunk, re.I)
            if sr_match:
                title = _clean_inline_html(sr_match.group(1))
        if not title:
            continue

        company = None
        company_url = None
        sub_match = re.search(r'class="base-search-card__subtitle"[^>]*>([\s\S]*?)</h4>', chunk, re.I)
        if sub_match:
            a_match = re.search(r'href="([^"]+)"', sub_match.group(1), re.I)
            if a_match:
                company_url = html.unescape(a_match.group(1)).split("?")[0]
            company = _clean_inline_html(sub_match.group(1)) or None

        loc_match = re.search(r'class="job-search-card__location"[^>]*>([\s\S]*?)</span>', chunk, re.I)
        location = _clean_inline_html(loc_match.group(1)) if loc_match else None

        dt_match = re.search(r'class="job-search-card__listdate[^"]*"[^>]*datetime="([^"]+)"', chunk, re.I)
        posted_date = dt_match.group(1) if dt_match else None

        results.append({
            "id": job_id,
            "title": title,
            "company": company or "Unknown Company",
            "company_url": company_url,
            "location": location or "",
            "date": posted_date or "",
            "url": f"https://www.linkedin.com/jobs/view/{job_id}",
            "original_url": url,
            "source_board": "LinkedIn",
        })
    return results


def parse_linkedin_guest_detail(raw_html: str, job_id: str) -> Dict[str, Any]:
    """Parses a LinkedIn jobs-guest single posting HTML page and runs Posting Guard."""
    title_match = re.search(
        r'class="(?:top-card-layout__title|topcard__title)[^"]*"[^>]*>([\s\S]*?)</h[12]>',
        raw_html,
        re.I,
    )
    title = _clean_inline_html(title_match.group(1)) if title_match else "(Untitled Role)"

    org_match = re.search(
        r'class="topcard__org-name-link[^"]*"[^>]*href="([^"]+)"[^>]*>([\s\S]*?)</a>',
        raw_html,
        re.I,
    )
    company = _clean_inline_html(org_match.group(2)) if org_match else None
    if not company:
        org_fallback = re.search(r'class="topcard__flavor"[^>]*>([\s\S]*?)</span>', raw_html, re.I)
        if org_fallback:
            company = _clean_inline_html(org_fallback.group(1))

    loc_match = re.search(
        r'class="topcard__flavor topcard__flavor--bullet"[^>]*>([\s\S]*?)</span>',
        raw_html,
        re.I,
    )
    location = _clean_inline_html(loc_match.group(1)) if loc_match else None

    desc_html = (
        _extract_div_content(raw_html, "show-more-less-html__markup")
        or _extract_div_content(raw_html, "description__text")
        or ""
    )
    cleaned_desc, guard_findings = run_posting_guard(desc_html, mode="html")

    criteria: Dict[str, str] = {}
    item_re = re.compile(
        r'class="description__job-criteria-subheader"[^>]*>([\s\S]*?)</h3>[\s\S]*?'
        r'class="description__job-criteria-text[^"]*"[^>]*>([\s\S]*?)</span>',
        re.I,
    )
    for cm in item_re.finditer(raw_html):
        criteria[_clean_inline_html(cm.group(1)).lower()] = _clean_inline_html(cm.group(2))

    desc_start = re.search(r'class="(?:show-more-less-html__markup|description__text)', raw_html, re.I)
    topcard = raw_html[:desc_start.start()] if desc_start else raw_html
    is_active = not bool(re.search(r"closed-job__flavor|no longer accepting applications", topcard, re.I))

    canonical_url = f"https://www.linkedin.com/jobs/view/{job_id}"
    header_lines = [
        f"Job Title: {title}",
        f"Company: {company or 'Unknown'}",
        f"Location: {location or 'Unspecified'}",
    ]
    if criteria.get("seniority level"):
        header_lines.append(f"Seniority: {criteria['seniority level']}")
    if criteria.get("employment type"):
        header_lines.append(f"Employment Type: {criteria['employment type']}")
    if criteria.get("job function"):
        header_lines.append(f"Job Function: {criteria['job function']}")
    if criteria.get("industries"):
        header_lines.append(f"Industries: {criteria['industries']}")
    header_lines.append(f"Posting Status: {'ACTIVE' if is_active else 'CLOSED / NO LONGER ACCEPTING APPLICATIONS'}")
    header_lines.append("")
    header_lines.append(cleaned_desc or "(No description text found)")

    security_flags = list(guard_findings.get("security_flags") or [])
    if not is_active:
        security_flags.append("⚠️ Posting Status: LinkedIn indicates this job is CLOSED / no longer accepting applications.")

    return {
        "id": job_id,
        "title": title,
        "company": company,
        "location": location,
        "url": canonical_url,
        "description": cleaned_desc,
        "seniority": criteria.get("seniority level"),
        "employment_type": criteria.get("employment type"),
        "job_function": criteria.get("job function"),
        "industries": criteria.get("industries"),
        "is_active": is_active,
        "raw_text": "\n".join(header_lines),
        "security_flags": security_flags,
        "guard_findings": guard_findings,
    }


def fetch_linkedin_guest_detail(job_id_or_url: str) -> Optional[Dict[str, Any]]:
    """Fetches a single LinkedIn job posting via the unauthenticated jobs-guest API."""
    job_id = normalize_linkedin_job_id(job_id_or_url)
    if not job_id:
        return None
    raw_html = _linkedin_guest_fetch(f"{LINKEDIN_DETAIL_URL}/{job_id}")
    if not raw_html:
        return None
    return parse_linkedin_guest_detail(raw_html, job_id)


def search_linkedin_guest(
    query: str = "",
    location: str = "United States",
    remote: str = "",
    jobage_days: int = 0,
    page: int = 1,
    limit: int = 25,
    evaluated_ids: Optional[set] = None,
    seen_ids: Optional[set] = None,
    max_search_pages: int = 10,
    max_elapsed_seconds: float = 20.0,
) -> List[Dict[str, Any]]:
    """
    Searches live LinkedIn job postings using the unauthenticated jobs-guest endpoint.
    Pages through search results until `limit` NEW (unevaluated, unseen) postings are
    discovered, `max_search_pages` is reached, 3 consecutive pages yield 0 new postings,
    or `max_elapsed_seconds` elapses. Returns all encountered postings tagged with
    their respective status ('evaluated', 'seen', 'new').
    """
    work_type_map = {
        "remote": "2",
        "hybrid": "3",
        "onsite": "1",
        "on-site": "1",
    }
    wt = work_type_map.get((remote or "").strip().lower())
    tpr = f"r{int(jobage_days) * 86400}" if jobage_days and int(jobage_days) > 0 else None

    target_new = max(1, int(limit))
    new_count = 0
    collected: List[Dict[str, Any]] = []
    seen_in_batch = set()
    start_offset = max(0, (max(1, int(page)) - 1) * 10)
    eval_set = evaluated_ids or set()
    seen_set = seen_ids or set()
    started_at = time.monotonic()
    consecutive_zero_new = 0

    for page_idx in range(max_search_pages):
        if page_idx > 0 and max_elapsed_seconds > 0 and (time.monotonic() - started_at) >= max_elapsed_seconds:
            break

        params: Dict[str, str] = {}
        if query and query.strip():
            params["keywords"] = query.strip()
        if location and location.strip():
            params["location"] = location.strip()
        if tpr:
            params["f_TPR"] = tpr
        if wt:
            params["f_WT"] = wt
        params["start"] = str(start_offset)

        url = f"{LINKEDIN_SEARCH_URL}?{urlencode(params)}"
        try:
            raw_html = _linkedin_guest_fetch(url, max_retries=2)
        except RuntimeError:
            if collected:
                break
            raise
        cards = parse_linkedin_guest_cards(raw_html)
        if not cards:
            break

        page_new = 0
        for card in cards:
            cid = card["id"]
            if cid not in seen_in_batch:
                seen_in_batch.add(cid)
                if cid in eval_set:
                    status = "evaluated"
                elif cid in seen_set:
                    status = "seen"
                else:
                    status = "new"

                card["status"] = status
                card["is_evaluated"] = (status == "evaluated")
                card["is_seen"] = (status == "seen")
                card["is_new"] = (status == "new")
                collected.append(card)

                if status == "new":
                    new_count += 1
                    page_new += 1
                    if new_count >= target_new:
                        return collected

        if page_new == 0:
            consecutive_zero_new += 1
            if consecutive_zero_new >= 3:
                break
        else:
            consecutive_zero_new = 0

        if len(cards) < 10:
            break
        start_offset += len(cards)
        time.sleep(0.25)

    return collected


def _format_freehire_salary(enrichment: Dict[str, Any]) -> str:
    if not enrichment:
        return ""
    s_min = enrichment.get("salary_min")
    s_max = enrichment.get("salary_max")
    if s_min is None and s_max is None:
        return ""
    cur = f"{enrichment.get('salary_currency')} " if enrichment.get("salary_currency") else ""
    per = f"/{enrichment.get('salary_period')}" if enrichment.get("salary_period") else ""
    if s_min is not None and s_max is not None:
        return f"{cur}{s_min}-{s_max}{per}"
    return f"{cur}{s_min if s_min is not None else s_max}{per}"


def search_freehire_jobs(
    query: str = "",
    work_mode: str = "",
    region: str = "",
    country: str = "",
    seniority: str = "",
    jobage_days: int = 0,
    page: int = 1,
    limit: int = 25,
    evaluated_ids: Optional[set] = None,
    seen_ids: Optional[set] = None,
    max_search_pages: int = 10,
) -> List[Dict[str, Any]]:
    """
    Searches tech job postings via the free, unauthenticated FreeHire REST API
    (https://freehire.me/api/v1/agent/jobs/search).
    Returns full descriptions directly in the search response for instant evaluation.
    Pages through search results until `limit` NEW postings are discovered or
    `max_search_pages` is reached. Returns all encountered postings tagged with
    their respective status ('evaluated', 'seen', 'new').
    """
    base_url = FREEHIRE_BASE_URL.rstrip("/")
    target_new = max(1, int(limit))
    page_size = min(50, max(1, int(limit)))
    current_offset = max(0, (page - 1) * limit)
    new_count = 0
    collected: List[Dict[str, Any]] = []
    seen_in_batch = set()
    eval_set = evaluated_ids or set()
    seen_set = seen_ids or set()

    for _ in range(max_search_pages):
        params: List[Tuple[str, str]] = []
        if query and query.strip():
            params.append(("q", query.strip()))
        params.append(("limit", str(page_size)))
        params.append(("offset", str(current_offset)))
        params.append(("description_format", "text"))

        if jobage_days and int(jobage_days) > 0:
            params.append(("posted_within_days", str(int(jobage_days))))
        if work_mode and work_mode.strip().lower() in ("remote", "hybrid", "onsite"):
            params.append(("work_mode", work_mode.strip().lower()))
        if region and region.strip().lower() in FREEHIRE_REGION_VALUES:
            params.append(("regions", region.strip().lower()))
        if country and country.strip():
            params.append(("countries", country.strip().upper()))
        if seniority and seniority.strip().lower() not in ("", "any"):
            params.append(("seniority", seniority.strip().lower()))

        url = f"{base_url}{FREEHIRE_AGENT_SEARCH_PATH}?{urlencode(params)}"
        headers = {
            "User-Agent": "SkippyJobSearch/1.0 (freehire-search)",
            "Accept": "application/json",
        }

        delay = 0.5
        payload = None
        for attempt in range(4):
            resp = _http_get(url, headers=headers, timeout=(5, 12), stream=True)
            if resp.status_code == 429 or resp.status_code >= 500:
                status_code = resp.status_code
                if callable(getattr(resp, "close", None)):
                    resp.close()
                if attempt == 3:
                    raise RuntimeError(f"FreeHire API rate-limited or unavailable (HTTP {status_code}).")
                time.sleep(delay + random.uniform(0.0, 0.3))
                delay = min(delay * 2, 5.0)
                continue
            resp.raise_for_status()
            payload = _read_bounded_json(resp, MAX_ATS_JSON_BYTES)
            break

        if not payload or not isinstance(payload, dict):
            break

        raw_jobs = payload.get("data") or []
        if not raw_jobs:
            break

        for item in raw_jobs:
            if not isinstance(item, dict):
                continue
            title = html.unescape(item.get("title") or "").strip() or "(Untitled Role)"
            company = (item.get("company") or "Unknown Company").strip()
            location = (item.get("location") or "").strip()
            posted_at = (item.get("posted_at") or "")[:10]
            job_url = (item.get("url") or "").strip()
            slug = (item.get("public_slug") or "").strip()
            if not job_url and slug:
                job_url = f"{base_url}/jobs/{slug}"

            norm_url = job_url.split("?")[0].split("#")[0].rstrip("/").lower() if job_url else ""
            job_key = slug or norm_url or title

            if job_key in seen_in_batch:
                continue
            seen_in_batch.add(job_key)

            if job_key in eval_set or norm_url in eval_set:
                status = "evaluated"
            elif job_key in seen_set or norm_url in seen_set:
                status = "seen"
            else:
                status = "new"

            enrichment = item.get("enrichment") or {}
            salary_str = _format_freehire_salary(enrichment)
            sen = enrichment.get("seniority") or ""
            emp_type = enrichment.get("employment_type") or ""
            w_mode = item.get("work_mode") or ""
            skills_list = item.get("skills") or []

            raw_desc = item.get("description") or ""
            if status == "new" and raw_desc:
                cleaned_desc, guard_findings = run_posting_guard(raw_desc, mode="auto")
                security_flags = list(guard_findings.get("security_flags") or [])
            else:
                cleaned_desc = raw_desc
                security_flags = []

            reality = item.get("reality") or {}
            if item.get("closed_at"):
                security_flags.append("⚠️ Posting Status: FreeHire indicates this job listing is CLOSED.")
            elif reality.get("fake_freshness"):
                repost_cnt = reality.get("repost_count", 1)
                security_flags.append(
                    f"⚠️ Repost / Ghost Job Notice: Flagged for fake freshness (reposted {repost_cnt} times)."
                )

            header_lines = [
                f"Job Title: {title}",
                f"Company: {company}",
                f"Location: {location or 'Unspecified'}",
            ]
            if w_mode:
                header_lines.append(f"Workplace Mode: {w_mode}")
            if sen:
                header_lines.append(f"Seniority: {sen}")
            if emp_type:
                header_lines.append(f"Employment Type: {emp_type}")
            if salary_str:
                header_lines.append(f"Salary: {salary_str}")
            if skills_list:
                header_lines.append(f"Listed Skills: {', '.join(str(s) for s in skills_list)}")
            header_lines.append("")
            header_lines.append(cleaned_desc or "(No description text provided)")

            collected.append({
                "id": slug or job_url,
                "title": title,
                "company": company,
                "location": location,
                "date": posted_at,
                "url": job_url,
                "work_mode": w_mode,
                "seniority": sen,
                "salary": salary_str,
                "skills": skills_list,
                "description": cleaned_desc,
                "raw_text": "\n".join(header_lines),
                "security_flags": security_flags,
                "source_board": "FreeHire",
                "status": status,
                "is_evaluated": (status == "evaluated"),
                "is_seen": (status == "seen"),
                "is_new": (status == "new"),
            })

            if status == "new":
                new_count += 1
                if new_count >= target_new:
                    return collected

        if len(raw_jobs) < page_size:
            break
        current_offset += len(raw_jobs)
        time.sleep(0.35)

    return collected


def _extract_guarded_text_from_html(html_content: str) -> Tuple[str, List[str]]:
    """
    Removes structural navigation chrome (<script>, <style>, <nav>, <footer>, <header>, <aside>),
    then runs Posting Guard's deterministic HTML cleaner to strip hidden CSS elements and
    invisible Unicode characters while scanning for prompt-injection lines.
    """
    soup = BeautifulSoup(html_content, "html.parser")
    for element in soup(["script", "style", "nav", "footer", "header", "aside"]):
        element.extract()
    cleaned_text, findings = run_posting_guard(str(soup), mode="html")
    lines = [line.strip() for line in cleaned_text.splitlines() if line.strip()]
    return "\n".join(lines), list(findings.get("security_flags") or [])


def _attach_ssrf_route_guard(page) -> None:
    """Blocks Playwright navigations and subresource requests to disallowed/private URLs before sending."""
    if page is None or not hasattr(page, "route") or not callable(getattr(page, "route")):
        return
    if getattr(page, "_skippy_ssrf_guarded", False):
        return

    def _route_handler(route):
        req_url = getattr(getattr(route, "request", None), "url", "") or ""
        low = req_url.strip().lower()
        if low.startswith(("data:", "blob:", "about:")):
            route.continue_()
            return
        if not is_safe_url(req_url):
            route.abort("blockedbyclient")
            return
        route.continue_()

    try:
        page.route("**/*", _route_handler)
        setattr(page, "_skippy_ssrf_guarded", True)
    except Exception as e:
        raise RuntimeError(f"Failed to attach SSRF route guard: {e}") from e


def scrape_job_with_guard(
    url: str,
    page: Page = None,
    allow_browser_fallback: bool = True,
) -> Tuple[str, List[str]]:
    """
    Scrapes a job URL and returns (cleaned_text, security_flags).
    Automatically routes LinkedIn job URLs to the unauthenticated LinkedIn Guest API,
    and runs Posting Guard on all scraped HTML.
    """
    if not is_safe_url(url):
        return f"Error: Disallowed or unsafe URL ({url}). Only public HTTP/HTTPS URLs are allowed.", []

    # 0. FAST PATH: LinkedIn Public Guest Detail API (bypasses login wall)
    linkedin_id = normalize_linkedin_job_id(url)
    if linkedin_id:
        err_detail = "no job description returned"
        try:
            detail = fetch_linkedin_guest_detail(linkedin_id)
            if detail and detail.get("description"):
                return detail["raw_text"], detail.get("security_flags", [])
        except Exception as e:
            err_detail = str(e) or type(e).__name__
        return (
            f"Error: Could not fetch LinkedIn job {linkedin_id} via public guest page ({err_detail}). "
            "Keep it in Extension Inbox to retry or open the posting in LinkedIn and send it directly.",
            [],
        )

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9",
    }

    # 1. OPTIMIZED BATCH MODE: If an active Playwright page is passed, use it directly
    if page:
        try:
            _attach_ssrf_route_guard(page)
            page.goto(url, wait_until="domcontentloaded", timeout=15000)
            current_url = getattr(page, "url", None)
            if isinstance(current_url, str) and current_url and not is_safe_url(current_url):
                return f"Error: URL redirected to a disallowed address: {current_url}", []
            html_content = page.content()
            return _extract_guarded_text_from_html(html_content)
        except Exception as e:
            return f"Error scraping URL via persistent browser context: {str(e)}", []

    # 2. STANDARD / MANUAL MODE: Attempt fast static fetch first with per-hop SSRF validation & size cap
    try:
        current_target = url
        response = None
        for _hop in range(6):
            if not is_safe_url(current_target):
                return f"Error: URL redirected to a disallowed address: {current_target}", []
            resp = _http_get(current_target, headers=headers, timeout=8, allow_redirects=False, stream=True)
            if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("Location"):
                next_target = urljoin(current_target, resp.headers["Location"])
                if callable(getattr(resp, "close", None)):
                    resp.close()
                current_target = next_target
                continue
            response = resp
            break

        if response is None:
            return "Error: Too many redirects.", []

        try:
            # Also validate any history/final URL if underlying transport followed redirects
            for hist_resp in getattr(response, "history", []) or []:
                hist_url = getattr(hist_resp, "url", "")
                if hist_url and not is_safe_url(hist_url):
                    return f"Error: URL redirected through a disallowed address: {hist_url}", []
            if getattr(response, "url", "") and not is_safe_url(response.url):
                return f"Error: URL redirected to a disallowed address: {response.url}", []

            content_type = (getattr(response, "headers", {}) or {}).get("Content-Type", "").lower()
            if any(content_type.startswith(prefix) for prefix in _BLOCKED_CONTENT_PREFIXES):
                return f"Error: Unsupported binary Content-Type ({content_type}).", []

            if response.status_code == 200:
                raw_body = _read_bounded_text(response, MAX_RESPONSE_BYTES)
                cleaned_text, sec_flags = _extract_guarded_text_from_html(raw_body)
                if len(cleaned_text) > 300:
                    return cleaned_text, sec_flags
        finally:
            if callable(getattr(response, "close", None)):
                response.close()
    except Exception:
        pass

    if not allow_browser_fallback:
        return "Error: Static fetch returned insufficient content (browser fallback required).", []

    # 3. MANUAL MODE FALLBACK: Spin up a temporary headless browser
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                temp_page = browser.new_page(user_agent=headers["User-Agent"])
                _attach_ssrf_route_guard(temp_page)
                temp_page.goto(url, wait_until="domcontentloaded", timeout=15000)
                current_url = getattr(temp_page, "url", None)
                if isinstance(current_url, str) and current_url and not is_safe_url(current_url):
                    return f"Error: URL redirected to a disallowed address: {current_url}", []
                html_content = temp_page.content()
                return _extract_guarded_text_from_html(html_content)
            finally:
                try:
                    browser.close()
                except Exception:
                    pass
    except Exception as e:
        return f"Error scraping URL via temporary browser: {str(e)}", []


def _log_scraper_error(message: str):
    """Outputs an error cleanly to Streamlit UI if in a request context, otherwise prints."""
    try:
        from streamlit.runtime.scriptrunner import get_script_run_ctx
        if get_script_run_ctx(suppress_warning=True) is not None:
            st.error(message)
            return
    except Exception:
        pass
    print(f"[Scraper Error] {message}")


def scrape_universal_search_results(search_url: str) -> list[str]:
    """Attempts to auto-discover job links from ANY job board search page with URL validation."""
    if not is_safe_url(search_url):
        _log_scraper_error(f"Disallowed or unsafe search URL: {search_url}")
        return []

    job_urls = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36")
                _attach_ssrf_route_guard(page)

                # Tell Playwright not to wait for background analytics/ads
                page.goto(search_url, wait_until="domcontentloaded", timeout=20000)
                current_url = getattr(page, "url", None)
                if isinstance(current_url, str) and current_url and not is_safe_url(current_url):
                    _log_scraper_error(f"Disallowed redirect target: {current_url}")
                    return []

                # Wait specifically for links to appear
                page.wait_for_selector("a", timeout=10000)

                all_links = page.eval_on_selector_all("a", "elements => elements.map(e => e.href)")
                valid_keywords = (
                    '/job/', '/jobs/', '/careers/', '/posting/', '/position/',
                    'reqid=', '/role/', '/opening/', '/openings/', '/opportunity/',
                    '/opportunities/', '/remote-jobs/', '/remote-job/'
                )

                candidate_links = list(dict.fromkeys(
                    link for link in all_links
                    if isinstance(link, str) and any(keyword in link.lower() for keyword in valid_keywords)
                ))
                for link in candidate_links:
                    if is_safe_url(link):
                        job_urls.append(link)
            finally:
                try:
                    browser.close()
                except Exception:
                    pass
    except Exception as e:
        _log_scraper_error(f"Error scraping search page: {str(e)}")

    return job_urls


def extract_ats_board_info(url_or_token: str, default_platform: str = "greenhouse") -> tuple[str, str]:
    """
    Parses a board token and platform from either a direct URL or token slug.
    Examples:
      - 'https://boards.greenhouse.io/anthropic' -> ('greenhouse', 'anthropic')
      - 'https://jobs.ashbyhq.com/openai' -> ('ashby', 'openai')
      - 'https://jobs.lever.co/stripe' -> ('lever', 'stripe')
      - 'anthropic' -> (default_platform, 'anthropic')
    """
    raw = (url_or_token or "").strip()
    if not raw:
        return default_platform, ""

    gh_match = re.search(r"(?:boards\.greenhouse\.io|greenhouse\.io)/([^/?#]+)", raw, re.I)
    if gh_match:
        return "greenhouse", gh_match.group(1).lower()

    ashby_match = re.search(r"jobs\.ashbyhq\.com/([^/?#]+)", raw, re.I)
    if ashby_match:
        return "ashby", ashby_match.group(1).lower()

    lever_match = re.search(r"jobs\.lever\.co/([^/?#]+)", raw, re.I)
    if lever_match:
        return "lever", lever_match.group(1).lower()

    slug = re.sub(r"[^a-zA-Z0-9_-]", "", raw).lower()
    return default_platform.lower(), slug


def _normalize_ats_url_sets(evaluated_urls: Optional[set], seen_urls: Optional[set]) -> tuple[set, set]:
    eval_set = {normalize_job_url(u) for u in (evaluated_urls or set()) if u}
    seen_set = {normalize_job_url(u) for u in (seen_urls or set()) if u}
    return eval_set, seen_set


def _fetch_ats_json(url: str, label: str, suppress_errors: bool = False) -> Any:
    """Fetches and bounds-checks JSON from a public ATS API endpoint."""
    session = _get_http_session()
    headers = {"User-Agent": "SkippyCareerBot/2.0 (Career Automation & Intelligence Engine)"}
    req_timeout = (4, 8) if suppress_errors else (5, 12)
    try:
        resp = session.get(url, headers=headers, timeout=req_timeout, stream=True)
        if resp.status_code != 200:
            if callable(getattr(resp, "close", None)):
                resp.close()
            if not suppress_errors:
                _log_scraper_error(f"{label} API returned HTTP {resp.status_code}")
            return None
        return _read_bounded_json(resp)
    except Exception as e:
        if not suppress_errors:
            _log_scraper_error(f"Failed to fetch {label}: {e}")
        return None


def fetch_greenhouse_board(
    board_token: str,
    limit: int = 50,
    evaluated_urls: Optional[set] = None,
    seen_urls: Optional[set] = None,
    suppress_errors: bool = False,
) -> list[dict]:
    """
    Fetches active job openings directly from Greenhouse's public board API.
    Zero-authentication, rate-limit compliant, clean JSON extraction.
    Endpoint: https://boards-api.greenhouse.io/v1/boards/{board_token}/jobs?content=true
    """
    _, clean_token = extract_ats_board_info(board_token, default_platform="greenhouse")
    if not clean_token:
        return []

    url = f"https://boards-api.greenhouse.io/v1/boards/{clean_token}/jobs?content=true"
    data = _fetch_ats_json(url, f"Greenhouse board '{clean_token}'", suppress_errors=suppress_errors)
    if data is None:
        return []

    jobs = data.get("jobs", []) if isinstance(data, dict) else []
    results = []
    eval_set, seen_set = _normalize_ats_url_sets(evaluated_urls, seen_urls)

    for item in jobs:
        if len(results) >= limit:
            break
        job_url = item.get("absolute_url") or ""
        norm_url = normalize_job_url(job_url)
        is_eval = norm_url in eval_set
        is_seen = is_eval or norm_url in seen_set
        status = "evaluated" if is_eval else ("seen" if is_seen else "new")

        title = item.get("title", "")
        loc_obj = item.get("location") or {}
        location = loc_obj.get("name", "Not Specified") if isinstance(loc_obj, dict) else str(loc_obj)
        departments = [d.get("name") for d in (item.get("departments") or []) if isinstance(d, dict) and d.get("name")]
        dept_str = ", ".join(departments) if departments else "General"

        html_content = html.unescape(item.get("content") or "")
        clean_text = ""
        sec_flags = []
        if html_content:
            if status == "new":
                clean_text, guard_findings = run_posting_guard(html_content, mode="html")
                sec_flags = list(guard_findings.get("security_flags") or [])
            else:
                clean_text = _clean_inline_html(html_content)

        results.append({
            "id": f"gh_{item.get('id')}",
            "title": title,
            "company": clean_token.replace("-", " ").title(),
            "location": location,
            "department": dept_str,
            "url": job_url,
            "date": item.get("updated_at", "")[:10] if item.get("updated_at") else "",
            "description": clean_text,
            "raw_text": clean_text,
            "security_flags": sec_flags,
            "source": f"Greenhouse ({clean_token})",
            "status": status,
            "is_evaluated": is_eval,
            "is_seen": is_seen,
            "is_new": (status == "new"),
        })
    return results


def fetch_ashby_board(
    board_token: str,
    limit: int = 50,
    evaluated_urls: Optional[set] = None,
    seen_urls: Optional[set] = None,
    suppress_errors: bool = False,
) -> list[dict]:
    """
    Fetches active job openings directly from Ashby's public job board API.
    Zero-authentication, clean JSON extraction.
    Endpoint: https://api.ashbyhq.com/posting-api/job-board/{board_token}
    """
    _, clean_token = extract_ats_board_info(board_token, default_platform="ashby")
    if not clean_token:
        return []

    url = f"https://api.ashbyhq.com/posting-api/job-board/{clean_token}"
    data = _fetch_ats_json(url, f"Ashby board '{clean_token}'", suppress_errors=suppress_errors)
    if data is None:
        return []

    jobs = data.get("jobs", []) if isinstance(data, dict) else []
    results = []
    eval_set, seen_set = _normalize_ats_url_sets(evaluated_urls, seen_urls)

    for item in jobs:
        if len(results) >= limit:
            break
        job_url = item.get("jobUrl") or item.get("applyUrl") or f"https://jobs.ashbyhq.com/{clean_token}/{item.get('id')}"
        norm_url = normalize_job_url(job_url)
        is_eval = norm_url in eval_set
        is_seen = is_eval or norm_url in seen_set
        status = "evaluated" if is_eval else ("seen" if is_seen else "new")

        title = item.get("title", "")
        location = item.get("location", "") or ("Remote" if item.get("isRemote") else "Not Specified")
        dept_str = item.get("department", "General")

        clean_text = item.get("descriptionPlain") or ""
        sec_flags = []
        if status == "new":
            if not clean_text and item.get("descriptionHtml"):
                clean_text, guard_findings = run_posting_guard(html.unescape(item.get("descriptionHtml")), mode="html")
                sec_flags = list(guard_findings.get("security_flags") or [])
            elif clean_text:
                clean_text, guard_findings = run_posting_guard(clean_text, mode="text")
                sec_flags = list(guard_findings.get("security_flags") or [])
        elif not clean_text and item.get("descriptionHtml"):
            clean_text = _clean_inline_html(html.unescape(item.get("descriptionHtml")))

        results.append({
            "id": f"ashby_{item.get('id')}",
            "title": title,
            "company": clean_token.replace("-", " ").title(),
            "location": location,
            "department": dept_str,
            "url": job_url,
            "date": item.get("publishedAt", "")[:10] if item.get("publishedAt") else "",
            "description": clean_text,
            "raw_text": clean_text,
            "security_flags": sec_flags,
            "source": f"Ashby ({clean_token})",
            "status": status,
            "is_evaluated": is_eval,
            "is_seen": is_seen,
            "is_new": (status == "new"),
        })
    return results


def fetch_lever_board(
    board_token: str,
    limit: int = 50,
    evaluated_urls: Optional[set] = None,
    seen_urls: Optional[set] = None,
    suppress_errors: bool = False,
) -> list[dict]:
    """
    Fetches active job openings directly from Lever's public postings API.
    Zero-authentication, clean JSON extraction.
    Endpoint: https://api.lever.co/v0/postings/{board_token}?mode=json
    """
    _, clean_token = extract_ats_board_info(board_token, default_platform="lever")
    if not clean_token:
        return []

    url = f"https://api.lever.co/v0/postings/{clean_token}?mode=json"
    data = _fetch_ats_json(url, f"Lever board '{clean_token}'", suppress_errors=suppress_errors)
    if not isinstance(data, list):
        return []

    results = []
    eval_set, seen_set = _normalize_ats_url_sets(evaluated_urls, seen_urls)

    for item in data:
        if len(results) >= limit:
            break
        job_url = item.get("hostedUrl") or item.get("applyUrl") or ""
        norm_url = normalize_job_url(job_url)
        is_eval = norm_url in eval_set
        is_seen = is_eval or norm_url in seen_set
        status = "evaluated" if is_eval else ("seen" if is_seen else "new")

        title = item.get("text", "")
        cats = item.get("categories") or {}
        location = cats.get("location", "Not Specified") if isinstance(cats, dict) else "Not Specified"
        team = cats.get("team", "General") if isinstance(cats, dict) else "General"
        desc_sections: list[str] = []
        sec_flags: list[str] = []

        def _append_guarded(raw_val: str, mode: str, heading: str = "") -> None:
            raw_str = (raw_val or "").strip()
            if not raw_str:
                return
            source_str = html.unescape(raw_str) if mode == "html" else raw_str
            if status == "new":
                cleaned_part, guard_findings = run_posting_guard(source_str, mode=mode)
                for fl in guard_findings.get("security_flags") or []:
                    if fl and fl not in sec_flags:
                        sec_flags.append(fl)
                part_text = (cleaned_part or "").strip()
            else:
                part_text = _clean_inline_html(source_str) if mode == "html" else source_str
            if not part_text:
                return
            desc_sections.append(f"{heading}\n{part_text}" if heading else part_text)

        if item.get("descriptionPlain"):
            _append_guarded(item.get("descriptionPlain"), mode="text")
        elif item.get("description"):
            _append_guarded(item.get("description"), mode="html")

        for lst in item.get("lists") or []:
            if not isinstance(lst, dict):
                continue
            list_heading = (lst.get("text") or "").strip()
            list_content = lst.get("content") or ""
            if list_content:
                _append_guarded(list_content, mode="html", heading=list_heading)
            elif list_heading:
                _append_guarded(list_heading, mode="text")

        if item.get("additionalPlain"):
            _append_guarded(item.get("additionalPlain"), mode="text")
        elif item.get("additional"):
            _append_guarded(item.get("additional"), mode="html")

        clean_text = "\n\n".join(desc_sections)

        created_ms = item.get("createdAt", 0)
        date_str = ""
        if created_ms:
            try:
                date_str = datetime.fromtimestamp(created_ms / 1000.0).strftime("%Y-%m-%d")
            except Exception:
                pass

        results.append({
            "id": f"lever_{item.get('id')}",
            "title": title,
            "company": clean_token.replace("-", " ").title(),
            "location": location,
            "department": team,
            "url": job_url,
            "date": date_str,
            "description": clean_text,
            "raw_text": clean_text,
            "security_flags": sec_flags,
            "source": f"Lever ({clean_token})",
            "status": status,
            "is_evaluated": is_eval,
            "is_seen": is_seen,
            "is_new": (status == "new"),
        })
    return results


def fetch_ats_board_jobs(
    platform: str,
    token_or_url: str,
    limit: int = 50,
    evaluated_urls: Optional[set] = None,
    seen_urls: Optional[set] = None,
) -> list[dict]:
    """Unified router for fetching jobs from Greenhouse, Ashby, or Lever public boards."""
    detected_plat, token = extract_ats_board_info(token_or_url, default_platform=platform)
    plat = (detected_plat or platform).lower()
    if "greenhouse" in plat:
        return fetch_greenhouse_board(token, limit=limit, evaluated_urls=evaluated_urls, seen_urls=seen_urls)
    elif "ashby" in plat:
        return fetch_ashby_board(token, limit=limit, evaluated_urls=evaluated_urls, seen_urls=seen_urls)
    elif "lever" in plat:
        return fetch_lever_board(token, limit=limit, evaluated_urls=evaluated_urls, seen_urls=seen_urls)
    elif "auto" in plat or not plat:
        for candidate_plat, fetcher in [
            ("greenhouse", fetch_greenhouse_board),
            ("ashby", fetch_ashby_board),
            ("lever", fetch_lever_board),
        ]:
            res = fetcher(token, limit=limit, evaluated_urls=evaluated_urls, seen_urls=seen_urls, suppress_errors=True)
            if res:
                return res
        return []
    return []
