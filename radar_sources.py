"""Public scientific API and proceedings adapters."""
from datetime import timedelta
from email.utils import parsedate_to_datetime
import os
import re
from urllib.parse import quote, urlsplit

from radar_core import (
    ATOM, BERLIN, SourceError, arxiv_id, as_day, as_doi, cursor_pages, date_parts, first,
    offset_pages, public_url, row,
)

def crossref(fetch, start, end, term, date_field):
    size = 1000
    params = {
        "query.title": term, "rows": size,
        "select": "DOI,title,abstract,type,published,published-online,posted,container-title,relation",
        "filter": f"from-{date_field}:{start},until-{date_field}:{end}",
    }

    def request(cursor):
        return fetch("https://api.crossref.org/works", {**params, "cursor": cursor})["message"]

    def unpack(page):
        records = page["items"]
        next_cursor = page.get("next-cursor") if len(records) >= size else None
        if len(records) >= size and not next_cursor:
            raise SourceError("full Crossref page without next cursor")
        return records, next_cursor

    for obj in cursor_pages("*", request, unpack, stateful=True):
        ident = as_doi(obj.get("DOI"))
        if not ident:
            raise SourceError("Crossref work without DOI")
        versions = {}
        for relation in ("is-preprint-of", "has-preprint", "is-version-of", "has-version"):
            links = obj.get("relation", {}).get(relation, [])
            values = sorted({as_doi(link.get("id")) for link in links} - {""})
            if values:
                versions[relation] = values
        record = row("crossref", ident, first(obj.get("title")), obj.get("abstract"),
                     events={"publication": date_parts(obj.get("published")),
                             "online_publication": date_parts(obj.get("published-online")),
                             "first_posted": date_parts(obj.get("posted"))},
                     identifiers={"doi": ident}, url="https://doi.org/" + quote(ident, safe="/:().;-_"),
                     kind=obj.get("type", "unknown"), venue=first(obj.get("container-title")))
        record["version_links"] = versions
        yield record


def alex_abstract(inverted):
    positions = [(index, word) for word, indices in (inverted or {}).items() for index in indices]
    return " ".join(word for _, word in sorted(positions))


def openalex(fetch, start, end, term):
    api_key = os.getenv("OPENALEX_API_KEY", "").strip()
    size = 100
    params = {
        "search": f'"{term}"', "per_page": size,
        "filter": f"from_publication_date:{start},to_publication_date:{end}",
        "select": "id,doi,display_name,publication_date,publication_year,abstract_inverted_index,primary_location,locations,type",
        "sort": "publication_date:asc",
    }
    if api_key:
        params["api_key"] = api_key

    def request(pagination):
        return fetch("https://api.openalex.org/works", {**params, **pagination})

    if api_key:
        def unpack(page):
            records = page["results"]
            return records, page["meta"].get("next_cursor") if records else None

        items = cursor_pages("*", lambda cursor: request({"cursor": cursor}), unpack)
    else:
        first_page = request({"page": 1})
        if first_page["meta"]["count"] > 10000 and start < end:
            midpoint = start + (end - start) // 2
            yield from openalex(fetch, start, midpoint, term)
            yield from openalex(fetch, midpoint + timedelta(days=1), end, term)
            return

        def get_page(offset):
            if offset % size:
                raise SourceError("OpenAlex returned a short page before its count")
            return first_page if offset == 0 else request({"page": 1 + offset // size})

        items = offset_pages(get_page, lambda page: (page["results"], page["meta"]["count"]),
                             size, maximum_offset=10000)

    for obj in items:
        ident = obj["id"].rstrip("/").rsplit("/", 1)[-1]
        primary = obj.get("primary_location") or {}
        primary_url = primary.get("landing_page_url") or ""
        locs = [primary, *(obj.get("locations") or [])]
        candidates = (arxiv_id(location.get("landing_page_url"))[0]
                      for location in locs if "arxiv.org/" in (location.get("landing_page_url") or ""))
        arxiv = next((candidate for candidate in candidates if candidate), "")
        yield row("openalex", ident, obj.get("display_name"), alex_abstract(obj.get("abstract_inverted_index")),
                  events={"index_publication": as_day(obj.get("publication_date"))},
                  identifiers={"doi": obj.get("doi"), "arxiv": arxiv, "openalex": ident},
                  url=primary_url or obj["id"], kind=obj.get("type", "unknown"),
                  venue=(primary.get("source") or {}).get("display_name", ""),
                  date_hint=str(obj.get("publication_year") or ""))


def scholar(fetch, start, end, terms):
    key = os.getenv("SEMANTIC_SCHOLAR_API_KEY", "").strip()
    headers = {"x-api-key": key} if key else {}
    params = {
        "query": " | ".join(f'"{term}"' for term in terms),
        "publicationDateOrYear": f"{start}:{end}",
        "fields": "title,abstract,publicationDate,year,externalIds,venue,url,publicationTypes",
        "sort": "paperId:asc",
    }

    def request(token):
        query = {**params, **({"token": token} if token else {})}
        return fetch("https://api.semanticscholar.org/graph/v1/paper/search/bulk", query, headers=headers)

    def unpack(page):
        records = page["data"]
        return records, page.get("token")

    for obj in cursor_pages("", request, unpack):
        ids = obj.get("externalIds") or {}
        yield row("semantic_scholar", obj["paperId"], obj.get("title"), obj.get("abstract"),
                  events={"index_publication": as_day(obj.get("publicationDate"))},
                  identifiers={"doi": ids.get("DOI"), "arxiv": ids.get("ArXiv"),
                               "acl": ids.get("ACL"), "dblp": ids.get("DBLP"),
                               "s2": obj["paperId"]},
                  url=obj.get("url"), kind=first(obj.get("publicationTypes")) or "unknown",
                  venue=obj.get("venue"), date_hint=str(obj.get("year") or ""))


def openreview(fetch, venue):
    size = 1000

    def request(offset):
        return fetch("https://api2.openreview.net/notes",
                     {"content.venueid": venue, "limit": size, "offset": offset, "sort": "number:asc"})

    def unpack(page):
        count = page.get("count")
        return page["notes"], int(count) if count is not None else None

    for note in offset_pages(request, unpack, size):
        content = {key: obj.get("value") for key, obj in note["content"].items() if isinstance(obj, dict)}
        if note.get("forum") != note.get("id") or not content.get("title"):
            continue
        ident = note["id"]
        yield row("openreview", ident, content.get("title"), content.get("abstract"),
                  events={"review_acceptance": as_day(note.get("pdate")),
                          "review_metadata_update": as_day(note.get("tmdate"))},
                  identifiers={"openreview": ident, "doi": content.get("doi")},
                  kind="venue_record", venue=content.get("venue") or venue,
                  version=str(note.get("tmdate") or ""))


def dblp(fetch, term):
    size = 500

    def request(offset):
        payload = fetch("https://dblp.org/search/publ/api", {
            "q": term, "format": "json", "h": size, "f": offset, "c": 0,
        })
        return payload["result"]["hits"]

    def unpack(hits):
        records = hits.get("hit", [])
        return records, int(hits["@total"])

    for hit in offset_pages(request, unpack, size):
        obj = hit["info"]
        value = obj.get("ee", "")
        eedition = value if isinstance(value, str) else first(value)
        possible_arxiv = arxiv_id(eedition)[0] if "arxiv.org/" in str(eedition) else ""
        yield row("dblp", obj["key"], obj.get("title"),
                  identifiers={"doi": obj.get("doi"), "arxiv": possible_arxiv, "dblp": obj["key"]},
                  url=obj.get("url", ""), kind=obj.get("type", "unknown"),
                  venue=obj.get("venue", ""), date_hint=str(obj.get("year") or ""))


ACL_VENUES = {"acl", "emnlp", "eacl", "naacl", "aacl", "ijcnlp", "findings", "coling", "cl", "tacl"}


def anthology(fetch, start, end):
    years = set(range(start.year, end.year + 1))
    tree = fetch("https://api.github.com/repos/acl-org/acl-anthology/git/trees/master", {"recursive": 1})
    if tree["truncated"]:
        raise SourceError("ACL directory listing truncated upstream")
    for item in tree["tree"]:
        match = re.fullmatch(r"data/xml/(\d{4})\.([a-z0-9-]+)\.xml", item["path"])
        if not match or int(match[1]) not in years or match[2] not in ACL_VENUES:
            continue
        path = item["path"]
        collection_id = path.split("/")[-1].removesuffix(".xml")
        root = fetch("https://raw.githubusercontent.com/acl-org/acl-anthology/master/" + path, format="xml")
        for volume in root.findall("volume"):
            year, month = volume.findtext("meta/year", ""), volume.findtext("meta/month", "")
            for paper in volume.findall("paper"):
                ident = f'{collection_id}-{volume.attrib["id"]}.{paper.attrib["id"]}'
                title = paper.find("title")
                if title is None:
                    continue
                yield row("acl_anthology", ident, " ".join(title.itertext()),
                          " ".join(paper.find("abstract").itertext()) if paper.find("abstract") is not None else "",
                          identifiers={"doi": paper.findtext("doi"), "acl": ident},
                          url="https://aclanthology.org/" + ident + "/", kind="proceedings_record",
                          venue=match[2], date_hint=f"{year or match[1]} {month}".strip())


FEEDS = {
    "openai": "https://openai.com/news/rss.xml",
    "deepmind": "https://deepmind.google/blog/rss.xml",
    "microsoft_research": "https://www.microsoft.com/en-us/research/blog/feed/",
    "bair": "https://bairblog.github.io/feed.xml",
}


def feed_items(fetch, name, address):
    seen = set()
    while address:
        if address in seen:
            raise SourceError("repeated feed continuation")
        seen.add(address)
        root = fetch(address, format="xml")
        if root.tag == ATOM + "feed":
            entries = root.findall(ATOM + "entry")
            for item in entries:
                links = [link for link in item.findall(ATOM + "link") if link.get("rel", "alternate") == "alternate"]
                url = links[0].get("href", "") if links else ""
                if not url:
                    continue
                yield row(name, public_url(url), item.findtext(ATOM + "title"),
                          item.findtext(ATOM + "summary") or item.findtext(ATOM + "content"),
                          events={"institutional_post": as_day(item.findtext(ATOM + "published")),
                                  "feed_update": as_day(item.findtext(ATOM + "updated"))},
                          url=url, kind="institutional_report")
            nxt = [link.get("href", "") for link in root.findall(ATOM + "link") if link.get("rel") == "next"]
        elif root.tag == "rss":
            channel = root.find("channel")
            if channel is None:
                raise SourceError("RSS without channel")
            for item in channel.findall("item"):
                url = item.findtext("link", "")
                stamp = item.findtext("pubDate", "")
                try:
                    day = parsedate_to_datetime(stamp).astimezone(BERLIN).date().isoformat() if stamp else ""
                except (ValueError, TypeError, OverflowError):
                    day = ""
                if url:
                    yield row(name, public_url(url), item.findtext("title"), item.findtext("description"),
                              events={"institutional_post": day}, url=url, kind="institutional_report")
            nxt = [link.get("href", "") for link in channel.findall(ATOM + "link") if link.get("rel") == "next"]
        else:
            raise SourceError("unsupported feed document")
        address = next(iter(nxt), "")
        if address and (urlsplit(address).scheme != "https" or urlsplit(address).hostname != urlsplit(FEEDS[name]).hostname):
            raise SourceError("feed continuation outside source host")
