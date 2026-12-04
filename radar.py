#!/usr/bin/env python3
"""Collect bibliographic records for LLM agent research with Python 3.11+."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
import fcntl
import json
import os
from pathlib import Path
import re
import tempfile

from radar_core import (
    BERLIN, TERMS, UTC, Fetch, SourceError, arxiv_query, digest, interval, normal_title, stable_json,
)
from radar_sources import FEEDS, anthology, crossref, dblp, feed_items, openalex, openreview, scholar

def catalogue_groups(history):
    snapshots = [entry["observations"][entry.get("latest", -1)] for entry in history.values()]
    parent = list(range(len(snapshots)))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    references = {}
    for i, item in enumerate(snapshots):
        title = normal_title(item["title"])
        aliases = [f"{namespace}:{value}" for namespace, value in item["identifiers"].items()]
        for targets in item.get("version_links", {}).values():
            aliases.extend(f"doi:{target}" for target in targets)
        if len(title.split()) >= 5:
            aliases.append("title:" + title)
        for key in aliases:
            if key in references:
                parent[root(i)] = root(references[key])
            else:
                references[key] = i

    groups = defaultdict(list)
    for i, key in enumerate(history):
        groups[root(i)].append((key, snapshots[i]))
    return list(groups.values())


def range_rows(history, start, end):
    lo, hi = interval(start, end)
    reports, review = [], []
    for group in catalogue_groups(history):
        signals = []
        entries = []
        relevance = "review"
        for key, item in group:
            if item["relevance"] == "relevant":
                relevance = "relevant"
            for snapshot in history[key]["observations"]:
                for label, day in snapshot["events"].items():
                    if lo <= day <= hi:
                        signals.append((day, label, key))
            entries.append(item)
        dated = sorted(set(signals), reverse=True)
        undated = any(not item["events"] and
                      (not item["date_hint"] or any(str(year) in item["date_hint"] for year in range(start.year, end.year + 1)))
                      for item in entries)
        if not dated and not undated:
            continue
        report = {
            "title": max(entries, key=lambda item: (item["relevance"] == "relevant", bool(item["url"]), len(item["title"])))["title"],
            "relevance": relevance,
            "signals": [{"date": day, "event": label, "record": key} for day, label, key in dated],
            "records": sorted(entries, key=lambda item: (item["source"], item["source_id"])),
        }
        if relevance == "relevant" and dated:
            reports.append(report)
        else:
            review.append(report)
    reports.sort(key=lambda obj: (obj["signals"][0]["date"], obj["title"]), reverse=True)
    review.sort(key=lambda obj: obj["title"].casefold())
    return reports, review


def collect(source, partitions, start, end, delay):
    fetch = Fetch(delay)
    accepted = {}
    audits = []
    lo, hi = interval(start, end)
    stop = False
    for label, records in partitions:
        counts = Counter()
        before_ok, before_attempts = fetch.ok, fetch.attempts
        status = "ok"
        error = ""
        if stop:
            status, error = "skipped", "provider unavailable earlier in this run"
        else:
            try:
                for item in records(fetch):
                    counts["retrieved"] += 1
                    if not item["title"] or not item["source_id"]:
                        counts["missing_metadata"] += 1
                        continue
                    if item["relevance"] == "out_of_scope":
                        counts["out_of_scope"] += 1
                        continue
                    if not item["events"]:
                        hint = item["date_hint"]
                        if hint and not any(str(year) in hint for year in range(start.year, end.year + 1)):
                            counts["outside_window"] += 1
                            continue
                        counts["missing_day"] += 1
                    elif not any(lo <= day <= hi for day in item["events"].values()):
                        counts["outside_window"] += 1
                        continue
                    counts[item["relevance"]] += 1
                    key = f'{item["source"]}:{item["source_id"]}'
                    fingerprint = digest(item)
                    if (key, fingerprint) in accepted:
                        counts["repeated_observation"] += 1
                    accepted[key, fingerprint] = item
            except SourceError as exc:
                status, error = "error", str(exc)
                stop = (error.startswith(("HTTP 401", "HTTP 403", "HTTP 429", "transport error",
                                              "provider verification challenge"))
                        and fetch.ok == before_ok)
            except (KeyError, AttributeError, ValueError, TypeError, IndexError) as exc:
                status, error = "error", f"unexpected source schema ({type(exc).__name__})"
            except Exception as exc:
                status, error = "error", f"internal adapter error ({type(exc).__name__})"
                stop = True
        audits.append({"partition": label, "status": status, "error": error, "counts": dict(counts),
                       "responses": fetch.ok - before_ok, "attempts": fetch.attempts - before_attempts})
    issues = [p for p in audits if p["status"] != "ok"]
    return {
        "source": source, "status": "partial" if issues and fetch.ok else "failed" if issues else "ok",
        "responses": fetch.ok, "attempts": fetch.attempts, "partitions": audits,
        "counts": dict(sum((Counter(p["counts"]) for p in audits), Counter())),
        "unique_observations": len(accepted),
    }, accepted


def jobs(start, end, history):
    tracked = []
    for entry in history.values():
        item = entry["observations"][-1]
        if item["source"] != "arxiv":
            continue
        if any(day >= start.isoformat() for day in item["events"].values()):
            tracked.append(item["source_id"])
    tracked.sort()
    arxiv_tasks = [("submissions", lambda fetch: arxiv_query(fetch, start, end))]
    for offset in range(0, len(tracked), 80):
        chunk = tracked[offset:offset + 80]
        arxiv_tasks.append((f"known-versions-{offset // 80 + 1}",
                            lambda fetch, ids=chunk: arxiv_query(fetch, start, end, ids=ids)))
    crossref_terms = ("LLM agent", "language model agent", "agentic", "tool calling",
                      "tool-using agent", "coding agent", "deep research agent", "model context protocol")
    crossref_tasks = [
        (f"{field}: {term}", lambda fetch, text=term, kind=field: crossref(fetch, start, end, text, kind))
        for term in crossref_terms for field in ("pub-date", "online-pub-date", "posted-date")
    ]
    alex_tasks = [(term, lambda fetch, text=term: openalex(fetch, start, end, text)) for term in TERMS]
    scholar_tasks = [
        (f"topic-batch-{i // 5 + 1}",
         lambda fetch, terms=TERMS[i:i + 5]: scholar(fetch, start, end, terms))
        for i in range(0, len(TERMS), 5)
    ]
    venues = [f"{prefix}/{year}/Conference"
              for year in range(max(2023, start.year - 1), end.year + 1)
              for prefix in ("ICLR.cc", "ICML.cc", "NeurIPS.cc")]
    review_tasks = [(venue, lambda fetch, v=venue: openreview(fetch, v)) for venue in venues + ["TMLR"]]
    dblp_terms = ("llm agent$", "language model agent$", "agentic", "tool calling", "computer using agent$",
                  "tool using agent$", "coding agent$", "multiagent language model", "deep research agent$")
    result = [
        ("arxiv", arxiv_tasks, 3.1),
        ("crossref", crossref_tasks, 0.55),
        ("openalex", alex_tasks, 0.55),
        ("semantic_scholar", scholar_tasks, 1.2),
        ("openreview", review_tasks, 0.75),
        ("dblp", [(term, lambda fetch, text=term: dblp(fetch, text)) for term in dblp_terms], 1.0),
        ("acl_anthology", [("official proceedings", lambda fetch: anthology(fetch, start, end))], 0.55),
    ]
    for source, address in FEEDS.items():
        result.append((source, [("public feed", lambda fetch, n=source, a=address: feed_items(fetch, n, a))], 0.75))
    return result


def atomic_json(path, value):
    path.parent.mkdir(exist_ok=True, parents=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def run(args, today):
    if args.bootstrap:
        start, end = date(2026, 11, 28), date(2026, 12, 4)
    elif args.start:
        start, end = args.start, args.end
    else:
        start, end = today - timedelta(days=29), today
    out = Path(args.output)
    state = out / "catalogue.json"
    history = json.loads(state.read_text(encoding="utf-8")) if state.exists() else {}
    sources = [job for job in jobs(start, end, history) if not args.source or job[0] in args.source]
    if args.source and {job[0] for job in sources} != set(args.source):
        raise SystemExit("Unknown --source")
    run_started = datetime.now(UTC).isoformat(timespec="seconds")
    audits = []
    new_versions = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(collect, name, specs, start, end, delay) for name, specs, delay in sources]
        for future in as_completed(futures):
            audit, found = future.result()
            audits.append(audit)
            print(f'{audit["source"]}: {audit["status"]}, {audit["responses"]} responses', flush=True)
            for (key, fingerprint), item in found.items():
                archive = history.setdefault(key, {"first_seen": run_started, "hashes": [], "observations": []})
                if fingerprint not in archive["hashes"]:
                    archive["hashes"].append(fingerprint)
                    archive["observations"].append(item)
                    new_versions += 1
                latest = archive["hashes"].index(fingerprint)
                archive["latest"] = latest
                archive["last_seen"] = run_started
    # A later API response can repeat an older snapshot. Keep observation history in arrival order.
    # Prefer the newest arXiv version explicitly when the same paper was seen twice in a run.
    for entry in history.values():
        rows = entry["observations"]
        if rows[-1]["source"] == "arxiv":
            number = lambda item: int(item["version"][1:]) if re.fullmatch(r"v\d+", item["version"]) else 0
            best = max(range(len(rows)), key=lambda i: (number(rows[i]), i))
            entry["latest"] = best
    status = "ok" if all(x["status"] == "ok" for x in audits) else "degraded"
    reports, review = range_rows(history, start, end)
    audit = {
        "schema_version": 1, "status": status, "started_utc": run_started,
        "completed_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "start": start.isoformat(), "end": end.isoformat(), "calendar": "Europe/Berlin",
        "source_subset": bool(args.source), "sources": audits, "catalogue_records": len(history),
        "included_clusters": len(reports), "review_clusters": len(review),
        "new_observations": new_versions,
    }
    atomic_json(state, history)
    label = str(start) + "_" + str(end)
    atomic_json(out / "windows" / f"{label}.json", {"audit": audit, "included": reports, "review": review})
    atomic_json(out / "audits" / f"{label}.json", audit)
    if not args.bootstrap and not args.source and not args.start:
        from_day = today - timedelta(days=6)
        weekly, uncertain = range_rows(history, from_day, today)
        days = {str(from_day + timedelta(days=i)): [] for i in range(7)}
        for cluster in weekly:
            evidence = [{"source": item["source"], "kind": item["kind"], "url": item["url"],
                         "venue": item["venue"]} for item in cluster["records"] if item["url"]]
            brief = {"title": cluster["title"], "signals": cluster["signals"], "evidence": evidence}
            days[cluster["signals"][0]["date"]].append(brief)
        paths = []
        for day, records in days.items():
            path = f"briefing/{day}.json"
            atomic_json(out / path, {"date": day, "records": records})
            paths.append({"date": day, "path": "data/" + path, "count": len(records)})
        atomic_json(out / "briefing.json", {
            "schema_version": 1, "status": status, "completed_utc": audit["completed_utc"],
            "briefing_start": str(from_day), "briefing_end": str(today),
            "included_clusters": len(weekly), "review_clusters": len(uncertain),
            "days": paths, "detail_report": f"data/windows/{label}.json",
            "sources": [{"name": source["source"], "status": source["status"],
                         "responses": source["responses"], "counts": source["counts"]}
                        for source in audits],
        })
    print(stable_json({"status": status, "start": str(start), "end": str(end),
                       "included": len(reports), "review": len(review),
                       "sources": {item["source"]: item["status"] for item in audits}}))
    return 0 if status == "ok" else 2



def verify(output):
    """Probe a known record independently of the topical search."""
    arxiv_test = "2612.03206"
    doi_test = "10.1038/nature14539"
    note_test = "KS8mIvetg2"
    scholar_test = "1706.03762"

    def check_arxiv(fetch):
        return any(item["source_id"] == arxiv_test
                   for item in arxiv_query(fetch, date(2026, 12, 2), date(2026, 12, 2), ids=[arxiv_test]))

    def check_crossref(fetch):
        obj = fetch("https://api.crossref.org/works/" + doi_test)
        return obj["message"]["DOI"].lower() == doi_test

    def check_alex(fetch):
        auth = os.getenv("OPENALEX_API_KEY", "").strip()
        obj = fetch("https://api.openalex.org/works/doi:" + doi_test, {"api_key": auth} if auth else None)
        return (obj.get("doi") or "").lower().endswith("/" + doi_test)

    def check_scholar(fetch):
        auth = os.getenv("SEMANTIC_SCHOLAR_API_KEY", "").strip()
        obj = fetch("https://api.semanticscholar.org/graph/v1/paper/ARXIV:" + scholar_test,
                    {"fields": "paperId,externalIds"}, headers={"x-api-key": auth} if auth else None)
        return obj["externalIds"].get("ArXiv") == scholar_test

    def check_review(fetch):
        obj = fetch("https://api2.openreview.net/notes", {"id": note_test})
        return any(note.get("id") == note_test for note in obj["notes"])

    def check_dblp(fetch):
        obj = fetch("https://dblp.org/search/publ/api",
                    {"q": "neural machine translation bahdanau", "format": "json", "h": 1, "c": 0})
        hits = obj["result"]["hits"]
        return int(hits["@total"]) > 0 and bool(hits["hit"][0]["info"].get("key"))

    checks = {
        "arxiv": check_arxiv, "crossref": check_crossref, "openalex": check_alex,
        "semantic_scholar": check_scholar, "openreview": check_review, "dblp": check_dblp,
    }

    def probe(pair):
        name, call = pair
        fetch = Fetch()
        try:
            found = call(fetch)
            return {"source": name, "status": "ok" if found else "unexpected_result",
                    "responses": fetch.ok, "attempts": fetch.attempts}
        except SourceError as exc:
            return {"source": name, "status": "failed", "error": str(exc),
                    "responses": fetch.ok, "attempts": fetch.attempts}
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            return {"source": name, "status": "unexpected_schema", "responses": fetch.ok,
                    "attempts": fetch.attempts}

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(probe, checks.items()))
    atomic_json(Path(output) / "source-probes.json", {
        "checked_utc": datetime.now(UTC).isoformat(timespec="seconds"), "results": results,
    })
    for result in results:
        print(result["source"], result["status"])
    return 0 if all(result["status"] == "ok" for result in results) else 2


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat)
    parser.add_argument("--end", type=date.fromisoformat)
    parser.add_argument("--bootstrap", action="store_true")
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--source", action="append")
    parser.add_argument("--output", default="data")
    args = parser.parse_args()
    today = datetime.now(BERLIN).date()
    if bool(args.start) != bool(args.end) or (args.bootstrap and args.start):
        parser.error("use --bootstrap or both --start and --end")
    if args.start and not args.start <= args.end <= today:
        parser.error("dates must be ordered and no later than today")
    if args.bootstrap and today < date(2026, 12, 4):
        parser.error("bootstrap window has not ended")
    output = Path(args.output)
    output.mkdir(exist_ok=True, parents=True)
    with (output / ".radar.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if args.verify:
            return verify(args.output)
        return run(args, today)


if __name__ == "__main__":
    raise SystemExit(main())
