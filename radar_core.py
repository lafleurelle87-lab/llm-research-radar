#!/usr/bin/env python3
"""Collect bibliographic records for LLM agent research with Python 3.11+."""
from calendar import month_abbr, month_name, monthrange
from datetime import date, datetime, time, timedelta, timezone
import gzip
from hashlib import sha256
from html import unescape
import json
import re
import time as pacing
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

BERLIN = ZoneInfo("Europe/Berlin")
UTC = timezone.utc
ATOM = "{http://www.w3.org/2005/Atom}"
OPENSEARCH = "{http://a9.com/-/spec/opensearch/1.1/}"
ARXIV_NS = "{http://arxiv.org/schemas/atom}"
ARXIV_API = "https://export.arxiv.org/api/query"
TERMS = (
    "LLM agent", "language model agent", "agentic", "multi agent",
    "tool use", "tool calling", "function calling", "computer use",
    "web agent", "coding agent", "deep research agent", "agent benchmark",
    "agent planning", "agent memory", "agent evaluation", "agent reliability",
    "agent safety", "agent orchestration", "model context protocol",
)
AGENT = re.compile(
    r"\bagents?\b|\bagentic\b|\btool[- ]?(?:us(?:e|ing)|call(?:s|ing)?)\b"
    r"|\bfunction[- ]?call(?:s|ing)?\b|\bcomputer[- ]?use\b|\bMCP\b"
    r"|\bmodel context protocol\b", re.I)
MODEL = re.compile(
    r"\b(?:llms?|vlms?|mllms?|language models?|foundation models?|"
    r"gpt(?:-\w+)?|claude|gemini|qwen|llama|deepseek)\b", re.I)
STRONG = re.compile(
    r"\bagentic\b|\b(?:deep research|coding|web|gui|browser|computer[- ]use) agents?\b"
    r"|\bmodel context protocol\b", re.I)
ARXIV_ID = re.compile(r"(?P<base>\d{4}\.\d{4,5}|[a-z-]+(?:\.[a-z-]+)?/\d{7})(?P<version>v\d+)?", re.I)
DOI = re.compile(r"10\.\d{4,9}/[^\s\"<>?#]+", re.I)
EMAIL = re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b")
KEY = re.compile(r"\b(?:gh[pousr]_|github_pat_|sk-(?:proj-)?)[A-Za-z0-9_\-]{10,}")


class SourceError(Exception):
    """Safe to record in the public audit."""


def clean(value):
    return " ".join(unescape(re.sub(r"<[^>]*>", " ", str(value or ""))).split())


def public_text(value):
    return KEY.sub("[redacted]", EMAIL.sub("[redacted]", clean(value)))


def public_url(value):
    parts = urlsplit(str(value or ""))
    if parts.scheme not in {"https", "http"} or not parts.hostname or parts.username or parts.password:
        return ""
    if KEY.search(unquote(parts.path)) or EMAIL.search(unquote(parts.path)):
        return ""
    return urlunsplit(("https", parts.netloc, parts.path, "", ""))


def as_doi(value):
    value = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", str(value or ""), flags=re.I)
    value = unquote(value).strip().lower()
    return value if DOI.fullmatch(value) and not KEY.search(value) and not EMAIL.search(value) else ""


def arxiv_id(value):
    value = re.sub(r"^.*?arxiv\.org/(?:abs|pdf)/|^arxiv:", "", str(value or ""), flags=re.I)
    match = ARXIV_ID.fullmatch(value.removesuffix(".pdf"))
    return (match["base"].lower(), match["version"] or "") if match else ("", "")


def as_day(value):
    if value is None:
        return ""
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value / 1000, UTC).astimezone(BERLIN).date().isoformat()
        raw = str(value)
        if len(raw) == 10:
            return date.fromisoformat(raw).isoformat()
        instant = datetime.fromisoformat(raw)
        if instant.tzinfo is None:
            return ""
        return instant.astimezone(BERLIN).date().isoformat()
    except (ValueError, OSError, OverflowError):
        return ""


def date_parts(obj):
    parts = (obj or {}).get("date-parts", [[]])[0]
    try:
        return date(*parts[:3]).isoformat() if len(parts) >= 3 else ""
    except (TypeError, ValueError):
        return ""


def interval(start, end):
    return start.isoformat(), end.isoformat()


def date_hint_overlaps(hint, start, end):
    """Use a known year or volume month without inventing a publication day."""
    match = re.fullmatch(r"(\d{4})(?:[ -]+(.*))?", hint or "")
    if not match:
        return True
    year = int(match[1])
    if not start.year <= year <= end.year:
        return False

    label = (match[2] or "").strip().casefold()
    months = set()
    if re.fullmatch(r"0?[1-9]|1[0-2]", label):
        months.add(int(label))
    else:
        words = set(re.findall(r"[a-z]+", label))
        for index in range(1, 13):
            names = {month_name[index].casefold(), month_abbr[index].casefold()}
            if words & names:
                months.add(index)
        if "sept" in words:
            months.add(9)
        if len(months) >= 2 and max(months) - min(months) >= 6:
            # A broad or year-crossing interval stays eligible.
            return True

    if not months:
        return True
    first_month, last_month = min(months), max(months)
    earliest = date(year, first_month, 1)
    latest = date(year, last_month, monthrange(year, last_month)[1])
    return earliest <= end and latest >= start


def normal_title(title):
    title = unicodedata.normalize("NFKC", title.casefold())
    return " ".join(re.findall(r"\w+", title))


def stable_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return sha256(stable_json(value).encode("utf-8")).hexdigest()


def first(items):
    return next(iter(items or []), "")


def row(source, sid, title, abstract="", *, events=None, identifiers=None,
        url="", kind="unknown", venue="", version="", date_hint=""):
    ids = {}
    for namespace, value in (identifiers or {}).items():
        if namespace == "doi":
            ident = as_doi(value)
        elif namespace == "arxiv":
            ident = arxiv_id(value)[0]
        else:
            ident = str(value or "")
            if not re.fullmatch(r"[A-Za-z0-9._:/\-]{1,128}", ident):
                ident = ""
        if ident:
            ids[namespace] = ident
    if ids.get("doi", "").startswith("10.48550/arxiv."):
        base = arxiv_id(ids["doi"].split("arxiv.", 1)[1])[0]
        if base:
            ids.setdefault("arxiv", base)
    if source == "openreview" and re.fullmatch(r"[A-Za-z0-9_-]{1,30}", sid):
        link = "https://openreview.net/forum?id=" + sid
    else:
        link = public_url(url)
    label = public_text(title)
    content = clean(title) + " " + clean(abstract)
    if STRONG.search(content) or (AGENT.search(content) and MODEL.search(content)):
        relevance = "relevant"
    elif AGENT.search(content) or MODEL.search(content):
        relevance = "review"
    else:
        relevance = "out_of_scope"
    return {
        "source": source, "source_id": public_text(sid), "title": label,
        "events": {name: day for name, day in (events or {}).items() if day},
        "identifiers": ids, "url": link, "kind": kind, "venue": public_text(venue),
        "version": public_text(version), "date_hint": public_text(date_hint),
        "relevance": relevance,
    }


def cursor_pages(first_cursor, request, unpack, *, stateful=False):
    seen = set()
    page_signatures = set()
    cursor = first_cursor
    while cursor is not None:
        key = str(cursor)
        if not stateful and key in seen:
            raise SourceError("repeated pagination cursor")
        seen.add(key)
        records, cursor = unpack(request(cursor))
        if records:
            signature = digest(records)
            if signature in page_signatures:
                raise SourceError("repeated cursor page")
            page_signatures.add(signature)
        yield from records


def offset_pages(request, unpack, size, *, maximum_offset=None):
    offset, previous = 0, None
    while True:
        if maximum_offset is not None and offset >= maximum_offset:
            raise SourceError("provider offset limit reached")
        records, total = unpack(request(offset))
        if not records:
            if total is not None and offset < total:
                raise SourceError("empty page before provider total")
            return
        signature = digest(records)
        if signature == previous:
            raise SourceError("repeated offset page")
        previous = signature
        yield from records
        offset += len(records)
        if total is not None and offset >= total:
            return
        if total is None and len(records) < size:
            return


class Fetch:
    def __init__(self, delay=0.4):
        self.delay = delay
        self.next_request = 0.0
        self.ok = 0
        self.attempts = 0

    def __call__(self, endpoint, params=None, *, headers=None, format="json"):
        address = endpoint + ("?" + urlencode(params) if params else "")
        request = Request(address, headers={"User-Agent": "llm-research-radar/1.0", **(headers or {})})
        for attempt in range(3):
            pacing.sleep(max(0, self.next_request - pacing.monotonic()))
            self.next_request = pacing.monotonic() + self.delay
            self.attempts += 1
            wait = 2 ** attempt
            try:
                with urlopen(request, timeout=25) as response:
                    content_type = response.headers.get("Content-Type", "")
                    body = response.read()
                if body.startswith(b"\x1f\x8b"):
                    try:
                        body = gzip.decompress(body)
                    except (OSError, EOFError) as error:
                        raise SourceError("invalid gzip response") from error
                if "text/html" in content_type and b"making sure you" in body[:2000].lower():
                    raise SourceError("provider verification challenge")
                if format == "xml":
                    value = ET.fromstring(body)
                elif format == "json":
                    value = json.loads(body)
                else:
                    raise ValueError("unsupported response format")
                self.ok += 1
                return value
            except HTTPError as error:
                failure = f"HTTP {error.code}"
                if error.code == 403 and b"ChallengeRequiredError" in error.read(2048):
                    raise SourceError("provider verification challenge") from None
                if error.code not in {408, 425, 429, 500, 502, 503, 504}:
                    raise SourceError(failure) from None
                retry_after = error.headers.get("Retry-After", "")
                try:
                    wait = max(wait, int(retry_after))
                except ValueError:
                    if retry_after:
                        try:
                            wait = max(wait, (parsedate_to_datetime(retry_after) - datetime.now(UTC)).total_seconds())
                        except (ValueError, TypeError):
                            pass
                if wait > 120:
                    raise SourceError(failure + " (provider asks for longer pause)") from None
            except (TimeoutError, URLError, OSError) as error:
                failure = f"transport error ({type(error).__name__})"
            except (ValueError, ET.ParseError):
                raise SourceError("invalid response body") from None
            if attempt < 2:
                pacing.sleep(wait)
        raise SourceError(failure)


def arxiv_query(fetch, start, end, *, ids=None):
    size = 200
    if ids:
        params = {"id_list": ",".join(ids)}
    else:
        lower = datetime.combine(start, time.min, BERLIN).astimezone(UTC)
        upper = datetime.combine(end + timedelta(days=1), time.min, BERLIN).astimezone(UTC)
        upper -= timedelta(minutes=1)
        term = " OR ".join(f'ti:"{term}" OR abs:"{term}"' for term in TERMS)
        params = {"search_query": f"({term}) AND submittedDate:[{lower:%Y%m%d%H%M} TO {upper:%Y%m%d%H%M}]"}
    params.update(sortBy="submittedDate", sortOrder="ascending", max_results=size)

    def request(offset):
        return fetch(ARXIV_API, {**params, "start": offset}, format="xml")

    def unpack(feed):
        total = int(feed.findtext(OPENSEARCH + "totalResults", "-1"))
        if total < 0:
            raise SourceError("arXiv returned no result count")
        return feed.findall(ATOM + "entry"), total

    if not ids and (end - start).days > 6:
        while start <= end:
            last = min(start + timedelta(days=6), end)
            yield from arxiv_query(fetch, start, last)
            start = last + timedelta(days=1)
        return
    for entry in offset_pages(
        request, lambda feed: ([ET.tostring(e, encoding="unicode") for e in unpack(feed)[0]], unpack(feed)[1]),
        size, maximum_offset=30000,
    ):
        entry = ET.fromstring(entry)
        link = entry.findtext(ATOM + "id", "")
        base, version = arxiv_id(link)
        if not base:
            raise SourceError("arXiv entry has no paper identifier")
        yield row("arxiv", base, entry.findtext(ATOM + "title"), entry.findtext(ATOM + "summary"),
                  events={"first_submission": as_day(entry.findtext(ATOM + "published")),
                          "source_revision": as_day(entry.findtext(ATOM + "updated")) if version != "v1" else ""},
                  identifiers={"arxiv": base, "doi": entry.findtext(ARXIV_NS + "doi")},
                  url="https://arxiv.org/abs/" + base + version, kind="preprint", version=version)
