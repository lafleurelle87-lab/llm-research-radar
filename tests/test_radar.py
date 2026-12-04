from datetime import date
from gzip import compress
from io import BytesIO
from unittest.mock import patch
from xml.etree import ElementTree as ET
import unittest

from radar import catalogue_groups, collect, range_rows
from radar_core import Fetch, SourceError, as_day, cursor_pages, date_hint_overlaps, offset_pages, row
from radar_sources import feed_items


START = date(2026, 11, 28)
END = date(2026, 12, 4)


class RadarTests(unittest.TestCase):
    def test_cursor_consumes_all_pages(self):
        pages = {"*": ([1, 2], "next"), "next": ([3], None)}
        self.assertEqual(list(cursor_pages("*", pages.__getitem__, lambda x: x)), [1, 2, 3])

    def test_repeated_cursor_fails(self):
        with self.assertRaises(SourceError):
            list(cursor_pages("*", lambda _: ([1], "*"), lambda x: x))

    def test_stateful_cursor_can_repeat_with_new_pages(self):
        pages = iter([([1], "scroll"), ([2], "scroll"), ([3], None)])
        records = cursor_pages("*", lambda _: next(pages), lambda x: x, stateful=True)
        self.assertEqual(list(records), [1, 2, 3])

    def test_stateful_cursor_stops_repeated_page(self):
        with self.assertRaisesRegex(SourceError, "repeated cursor page"):
            list(cursor_pages("*", lambda _: ([1], "scroll"), lambda x: x, stateful=True))

    def test_offset_uses_returned_count(self):
        pages = {0: ([1, 2], 4), 2: ([3], 4), 3: ([4], 4)}
        self.assertEqual(list(offset_pages(pages.__getitem__, lambda x: x, 2)), [1, 2, 3, 4])

    def test_early_empty_page_fails(self):
        with self.assertRaises(SourceError):
            list(offset_pages(lambda _: ([], 2), lambda x: x, 2))

    def test_local_calendar_at_midnight(self):
        self.assertEqual(as_day("2026-11-27T23:30:00Z"), "2026-11-28")
        self.assertEqual(as_day("2026-11-27"), "2026-11-27")
        self.assertEqual(as_day("2026-11"), "")

    def test_doi_preprint_alias_joins_different_titles(self):
        a = row("arxiv", "2612.12345", "LLM agents in customer support",
                identifiers={"arxiv": "2612.12345"})
        b = row("openalex", "W1", "Case study of modern digital assistants",
                identifiers={"doi": "https://doi.org/10.48550/arXiv.2612.12345"})
        history = {"a": {"observations": [a]}, "b": {"observations": [b]}}
        self.assertEqual(len(catalogue_groups(history)), 1)

    def test_volume_month_refines_eligibility_without_inventing_a_day(self):
        self.assertFalse(date_hint_overlaps("2026 April", START, END))
        self.assertTrue(date_hint_overlaps("2026 November–December", START, END))
        self.assertTrue(date_hint_overlaps("2026-12", START, END))
        self.assertTrue(date_hint_overlaps("2026", START, END))
        self.assertFalse(date_hint_overlaps("2025", START, END))

    def test_title_review_and_no_date(self):
        a = row("dblp", "conf/test/1", "Benchmarking LLM agents in business",
                date_hint="2026")
        history = {"a": {"observations": [a]}}
        included, review = range_rows(history, START, END)
        self.assertEqual(len(included), 0)
        self.assertEqual(len(review), 1)

    def test_revision_is_read_from_history_and_redaction_works(self):
        a = row("arxiv", "2612.12345", "LLM agent calibration",
                events={"first_submission": "2026-12-01"}, version="v1")
        b = row("arxiv", "2612.12345", "Improved LLM agent calibration contact@example.test",
                events={"first_submission": "2026-12-01", "source_revision": "2026-12-03"},
                version="v2", url="https://example.test/paper?key=private")
        history = {"a": {"observations": [a, b], "latest": 1}}
        included, _ = range_rows(history, START, END)
        self.assertEqual(len(included), 1)
        self.assertNotIn("contact@", included[0]["title"])
        self.assertEqual(included[0]["records"][0]["url"], "https://example.test/paper")
        self.assertEqual(len(included[0]["signals"]), 2)

    def test_feed_can_return_gzip_without_declaring_encoding(self):
        response = BytesIO(compress(b"<rss><channel/></rss>"))
        response.headers = {"Content-Type": "application/xml"}
        with patch("radar_core.urlopen", return_value=response):
            self.assertEqual(Fetch()("https://example.test/feed", format="xml").tag, "rss")

    def test_rss_publication_is_converted_to_berlin_day(self):
        rss = ET.fromstring(
            "<rss><channel><item><title>LLM agents</title>"
            "<link>https://openai.com/index/example/</link>"
            "<pubDate>Fri, 04 Dec 2026 23:30:00 GMT</pubDate></item></channel></rss>"
        )
        records = list(feed_items(lambda *args, **kwargs: rss, "openai", "https://openai.com/news/rss.xml"))
        self.assertEqual(records[0]["events"]["institutional_post"], "2026-12-05")

    def test_unexpected_adapter_exception_stays_local(self):
        def broken(fetch):
            raise NameError("detail must stay private")
        info, results = collect("example", [("broken", broken), ("skipped", broken)], START, END, 0)
        self.assertEqual(info["status"], "failed")
        self.assertEqual(info["partitions"][0]["error"], "internal adapter error (NameError)")
        self.assertEqual(info["partitions"][1]["status"], "skipped")
        self.assertEqual(results, {})

    def test_partial_source_keeps_observed_records(self):
        def stream(fetch):
            fetch.ok += 1
            yield row("example", "arxiv1", "Benchmarking LLM agents in business",
                      events={"publication": "2026-12-01"})
            raise SourceError("repeated pagination cursor")
        audit, found = collect("example", [("test", stream)], START, END, 0)
        self.assertEqual(audit["status"], "partial")
        self.assertEqual(len(found), 1)


if __name__ == "__main__":
    unittest.main()
