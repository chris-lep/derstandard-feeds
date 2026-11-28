"""Unit tests for build_feeds. Run with: python -m unittest"""

from __future__ import annotations

import dataclasses
import datetime as dt
import tempfile
import unittest
import urllib.error
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

import build_feeds as bf

TODAY = dt.date(2026, 11, 28)
KI = "Künstliche Intelligenz"
MEDIA_NS = "http://search.yahoo.com/mrss/"


def item_xml(story_id: int, title: str, pub: str) -> str:
    """An item shaped like derStandard's, including inline media RSS namespaces."""
    url = f"https://www.derstandard.at/story/{story_id}/slug?ref=rss"
    return (
        f'<item><guid isPermaLink="true">{url}</guid><link>{url}</link>'
        f"<title>{title}</title><description>Teaser {story_id}</description>"
        f"<pubDate>{pub}</pubDate>"
        f'<group xmlns="{MEDIA_NS}"><content width="150" url="https://i.ds.at/{story_id}.jpg" />'
        f'</group><credit xmlns="{MEDIA_NS}">Foto</credit></item>'
    )


def source_xml(*items: str) -> bytes:
    body = "".join(items)
    return (
        '﻿<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel>'
        f"<title>Wissenschaft</title>{body}</channel></rss>"
    ).encode()


def page(section_title: str) -> bytes:
    return f"<html><head><title>{section_title}</title></head></html>".encode()


ITEM_A = item_xml(1, "A", "Fri, 27 Nov 2026 10:00:00 Z")
ITEM_B = item_xml(2, "B", "Sat, 28 Nov 2026 10:00:00 Z")
ITEM_C = item_xml(3, "C", "Thu, 26 Nov 2026 10:00:00 Z")

FEED = bf.Feed(
    slug="ki",
    title="T",
    description="D",
    link="https://example.org",
    source="https://www.derstandard.at/rss/wissenschaft",
    section=KI,
    max_items=50,
)


def items(*xml: str) -> list[ET.Element]:
    return bf.parse_items(source_xml(*xml))


class ParseSectionTest(unittest.TestCase):
    def test_section_and_ressort(self) -> None:
        title = "Gerüchte um KI - Künstliche Intelligenz - derStandard.at &#x203A; Wissenschaft"
        self.assertEqual(bf.parse_section(page(title).decode()), (KI, "Wissenschaft"))

    def test_headline_containing_separator(self) -> None:
        title = "KI - Hype oder Wende? - Forschung Spezial - derStandard.at › Wissenschaft"
        self.assertEqual(
            bf.parse_section(page(title).decode()), ("Forschung Spezial", "Wissenschaft")
        )

    def test_hyphenated_section(self) -> None:
        title = "Neues Auto - E-Mobilität - derStandard.at › Wirtschaft"
        self.assertEqual(bf.parse_section(page(title).decode()), ("E-Mobilität", "Wirtschaft"))

    def test_article_without_section(self) -> None:
        title = "Kurzmeldung - derStandard.at › Wissenschaft"
        self.assertEqual(bf.parse_section(page(title).decode()), ("", "Wissenschaft"))

    def test_not_an_article(self) -> None:
        self.assertIsNone(bf.parse_section(page("derStandard.at").decode()))
        self.assertIsNone(bf.parse_section("<html></html>"))


class ItemHelpersTest(unittest.TestCase):
    def test_parse_items_handles_bom_and_namespaces(self) -> None:
        parsed = items(ITEM_A, ITEM_B)
        self.assertEqual([bf.article_id(i) for i in parsed], ["1", "2"])

    def test_article_url_drops_query(self) -> None:
        self.assertEqual(
            bf.article_url(items(ITEM_A)[0]), "https://www.derstandard.at/story/1/slug"
        )

    def test_unparsable_date_sorts_last(self) -> None:
        broken = item_xml(9, "X", "not a date")
        merged = bf.merge_items([], items(broken, ITEM_A), 10)
        self.assertEqual([bf.article_id(i) for i in merged], ["1", "9"])


class MergeItemsTest(unittest.TestCase):
    def test_newest_first_and_deduplicated(self) -> None:
        merged = bf.merge_items(items(ITEM_A, ITEM_C), items(ITEM_B, ITEM_A), 10)
        self.assertEqual([bf.article_id(i) for i in merged], ["2", "1", "3"])

    def test_capped(self) -> None:
        merged = bf.merge_items([], items(ITEM_A, ITEM_B, ITEM_C), 2)
        self.assertEqual([bf.article_id(i) for i in merged], ["2", "1"])

    def test_current_version_wins(self) -> None:
        edited = ITEM_A.replace("Teaser 1", "Edited teaser")
        merged = bf.merge_items(items(ITEM_A), items(edited), 10)
        self.assertEqual(merged[0].findtext("description"), "Edited teaser")


class UpdateSectionsTest(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.object(bf, "PAUSE_SECONDS", 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_looks_up_only_new_articles(self) -> None:
        state: bf.State = {"1": {"section": "Natur", "ressort": "Wissenschaft"}}
        title = "B - Künstliche Intelligenz - derStandard.at › Wissenschaft"
        with mock.patch.object(bf, "fetch", return_value=page(title)) as fetch:
            bf.update_sections(state, items(ITEM_A, ITEM_B), TODAY)
        fetch.assert_called_once_with("https://www.derstandard.at/story/2/slug")
        self.assertEqual(state["2"]["section"], KI)
        self.assertEqual(state["1"]["last_seen"], "2026-11-28")

    def test_failed_lookup_is_retried_until_limit(self) -> None:
        state: bf.State = {}
        error = urllib.error.URLError("down")
        with (
            mock.patch.object(bf, "fetch", side_effect=error) as fetch,
            self.assertLogs(bf.log, "WARNING"),
        ):
            for _ in range(bf.MAX_LOOKUP_ATTEMPTS + 2):
                bf.update_sections(state, items(ITEM_A), TODAY)
        self.assertEqual(fetch.call_count, bf.MAX_LOOKUP_ATTEMPTS)
        self.assertNotIn("section", state["1"])

    def test_all_lookups_failing_raises(self) -> None:
        with (
            mock.patch.object(bf, "fetch", return_value=page("derStandard.at")),
            self.assertLogs(bf.log, "WARNING") as logs,
            self.assertRaises(bf.LookupFailedError),
        ):
            bf.update_sections({}, items(ITEM_A, ITEM_B, ITEM_C), TODAY)
        self.assertEqual(len(logs.records), 3)

    def test_forget_old(self) -> None:
        state: bf.State = {"1": {"last_seen": "2026-10-01"}, "2": {"last_seen": "2026-11-20"}}
        bf.forget_old(state, TODAY)
        self.assertEqual(list(state), ["2"])


def feed(**overrides: object) -> bf.Feed:
    return dataclasses.replace(FEED, **overrides)


class FeedConfigTest(unittest.TestCase):
    def test_needs_exactly_one_of_section_or_other(self) -> None:
        with self.assertRaises(ValueError):
            feed(section=None)
        with self.assertRaises(ValueError):
            feed(other=True)
        self.assertTrue(feed(section=None, other=True).other)

    def test_slug_must_be_url_safe(self) -> None:
        for bad in ("Klima", "ki.xml", "/ki", "wissenschaft/", "a//b", "../x"):
            with self.subTest(slug=bad), self.assertRaises(ValueError):
                feed(slug=bad)
        self.assertEqual(feed(slug="wissenschaft/ki").slug, "wissenschaft/ki")


class SelectItemsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.source = items(ITEM_A, ITEM_B, ITEM_C, item_xml(4, "D", "Thu, 26 Nov 2026 09:00:00 Z"))
        self.state: bf.State = {
            "1": {"section": KI},
            "2": {"section": "Natur"},
            "3": {"attempts": 1},  # lookup pending
            "4": {"attempts": bf.MAX_LOOKUP_ATTEMPTS},  # lookup given up
        }
        self.other = feed(slug="other", section=None, other=True)

    def ids(self, selected: list[ET.Element]) -> list[str | None]:
        return [bf.article_id(i) for i in selected]

    def test_section_feed(self) -> None:
        selected = bf.select_items(FEED, [FEED, self.other], self.source, self.state)
        self.assertEqual(self.ids(selected), ["1"])

    def test_other_feed_gets_uncovered_and_given_up_articles(self) -> None:
        selected = bf.select_items(self.other, [FEED, self.other], self.source, self.state)
        self.assertEqual(self.ids(selected), ["2", "4"])

    def test_other_feed_ignores_section_feeds_of_other_sources(self) -> None:
        web_ki = feed(slug="web-ki", source="https://www.derstandard.at/rss/web")
        selected = bf.select_items(self.other, [web_ki, self.other], self.source, self.state)
        self.assertEqual(self.ids(selected), ["1", "2", "4"])


class UpdateFeedTest(unittest.TestCase):
    def setUp(self) -> None:
        self.docs = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def feed_ids(self, slug: str = "ki") -> list[str | None]:
        path = self.docs / f"{slug}.xml"
        return [bf.article_id(i) for i in bf.parse_items(path.read_bytes())]

    def test_writes_feed(self) -> None:
        self.assertTrue(bf.update_feed(FEED, "https://x.io", items(ITEM_C, ITEM_A), self.docs))
        self.assertEqual(self.feed_ids(), ["1", "3"])
        root = ET.parse(self.docs / "ki.xml").getroot()
        self.assertEqual(root.findtext("channel/title"), "T")
        self.assertEqual(
            root.find(f"channel/{{{bf.ATOM_NS}}}link").get("href"), "https://x.io/ki.xml"
        )

    def test_nested_slug(self) -> None:
        nested = feed(slug="wissenschaft/ki")
        bf.update_feed(nested, "https://x.io", items(ITEM_A), self.docs)
        self.assertEqual(self.feed_ids("wissenschaft/ki"), ["1"])

    def test_unchanged_feed_is_not_rewritten(self) -> None:
        bf.update_feed(FEED, "https://x.io", items(ITEM_A, ITEM_C), self.docs)
        before = (self.docs / "ki.xml").read_bytes()
        self.assertFalse(bf.update_feed(FEED, "https://x.io", items(ITEM_A, ITEM_C), self.docs))
        self.assertEqual((self.docs / "ki.xml").read_bytes(), before)

    def test_changed_settings_rewrite_the_feed(self) -> None:
        bf.update_feed(FEED, "https://x.io", items(ITEM_A), self.docs)
        renamed = feed(title="New title")
        self.assertTrue(bf.update_feed(renamed, "https://x.io", items(ITEM_A), self.docs))
        root = ET.parse(self.docs / "ki.xml").getroot()
        self.assertEqual(root.findtext("channel/title"), "New title")
        self.assertEqual(self.feed_ids(), ["1"])

    def test_keeps_articles_that_left_the_source(self) -> None:
        bf.update_feed(FEED, "https://x.io", items(ITEM_A), self.docs)
        bf.update_feed(FEED, "https://x.io", items(ITEM_C), self.docs)
        self.assertEqual(self.feed_ids(), ["1", "3"])

    def test_media_namespace_survives_round_trip(self) -> None:
        bf.update_feed(FEED, "https://x.io", items(ITEM_A), self.docs)
        text = (self.docs / "ki.xml").read_text("utf-8")
        self.assertIn(f'xmlns:media="{MEDIA_NS}"', text)
        self.assertIn("<media:content", text)


class RunTest(unittest.TestCase):
    def test_end_to_end(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        common = 'title = "T"\ndescription = "D"\nlink = "https://e.org"\nsource = "https://src"\n'
        (root / "feeds.toml").write_text(
            'site_url = "https://x.io"\n'
            f'[[feed]]\nslug = "w/ki"\n{common}section = "{KI}"\nmax_items = 50\n'
            f'[[feed]]\nslug = "w/other"\n{common}other = true\nmax_items = 50\n',
            "utf-8",
        )
        pages = {
            "https://src": source_xml(ITEM_A, ITEM_B),
            "https://www.derstandard.at/story/1/slug": page(
                "A - Künstliche Intelligenz - derStandard.at › Wissenschaft"
            ),
            "https://www.derstandard.at/story/2/slug": page(
                "B - Natur - derStandard.at › Wissenschaft"
            ),
        }
        paths = bf.Paths.under(root)
        with (
            mock.patch.object(bf, "fetch", side_effect=pages.__getitem__),
            mock.patch.object(bf, "PAUSE_SECONDS", 0),
        ):
            bf.run(paths, TODAY)
        for slug, expected in (("w/ki", ["1"]), ("w/other", ["2"])):
            written = bf.parse_items((paths.docs / f"{slug}.xml").read_bytes())
            self.assertEqual([bf.article_id(i) for i in written], expected)
        self.assertEqual(bf.load_state(paths.state)["2"]["section"], "Natur")


if __name__ == "__main__":
    unittest.main()
