"""Unit tests for build_feeds. Run with: python -m unittest"""

from __future__ import annotations

import dataclasses
import datetime as dt
import http.client
import logging
import re
import tempfile
import tomllib
import unittest
import urllib.error
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

import build_feeds as bf

TODAY = dt.date(2026, 11, 28)
KI = "Künstliche Intelligenz"
KI_PATH = "wissenschaft/kuenstlicheintelligenz"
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


def page(path: str | None, title: str = "A - Rubrik - derStandard.at › Ressort") -> bytes:
    """An article page; `path` None leaves out the section path."""
    meta = f'<meta name="cXenseParse:taxonomy" content="{path}" />' if path is not None else ""
    return f"<html><head><title>{title}</title>{meta}</head></html>".encode()


ITEM_A = item_xml(1, "A", "Fri, 27 Nov 2026 10:00:00 Z")
ITEM_B = item_xml(2, "B", "Sat, 28 Nov 2026 10:00:00 Z")
ITEM_C = item_xml(3, "C", "Thu, 26 Nov 2026 10:00:00 Z")

FEED = bf.Feed(
    slug="w/ki",
    name="KI",
    title="T",
    description="D",
    link="https://example.org",
    source="https://www.derstandard.at/rss/wissenschaft",
    paths=("w/ki",),
)


def items(*xml: str) -> list[ET.Element]:
    return bf.parse_items(source_xml(*xml))


class VersionTest(unittest.TestCase):
    def test_version_is_the_same_everywhere(self) -> None:
        root = Path(bf.__file__).parent
        project = tomllib.loads((root / "pyproject.toml").read_text("utf-8"))["project"]
        self.assertEqual(project["version"], bf.VERSION)
        latest = re.search(r"^## \[([^\]]+)\]", (root / "CHANGELOG.md").read_text("utf-8"), re.M)
        self.assertEqual(latest.group(1), bf.VERSION)


class ParseArticleTest(unittest.TestCase):
    def parse(self, path: str | None, title: str) -> tuple[str, str] | None:
        return bf.parse_article(page(path, title).decode())

    def test_path_and_section_name(self) -> None:
        title = "Gerüchte um KI - Künstliche Intelligenz - derStandard.at &#x203A; Wissenschaft"
        self.assertEqual(self.parse(KI_PATH, title), (KI_PATH, KI))

    def test_headline_containing_separator(self) -> None:
        title = "KI - Hype oder Wende? - Forschung Spezial - derStandard.at › Wissenschaft"
        self.assertEqual(self.parse("w/f", title), ("w/f", "Forschung Spezial"))

    def test_hyphenated_section(self) -> None:
        title = "Neues Auto - E-Mobilität - derStandard.at › Wirtschaft"
        self.assertEqual(self.parse("w/e", title), ("w/e", "E-Mobilität"))

    def test_department_only(self) -> None:
        title = "Kurzmeldung - derStandard.at › Wissenschaft"
        self.assertEqual(self.parse("wissenschaft", title), ("wissenschaft", ""))

    def test_path_is_normalised(self) -> None:
        self.assertEqual(self.parse(" /Sport/Fussball/ ", "x"), ("sport/fussball", ""))

    def test_no_section_path(self) -> None:
        title = "A - Natur - derStandard.at › Wissenschaft"
        self.assertIsNone(self.parse(None, title))
        self.assertIsNone(self.parse("", title))
        self.assertIsNone(self.parse("a b", title))
        self.assertIsNone(bf.parse_article("<html></html>"))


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
        state: bf.State = {"1": {"path": "wissenschaft/natur", "section": "Natur"}}
        title = "B - Künstliche Intelligenz - derStandard.at › Wissenschaft"
        with mock.patch.object(bf, "fetch", return_value=page(KI_PATH, title)) as fetch:
            bf.update_sections(state, items(ITEM_A, ITEM_B), TODAY)
        fetch.assert_called_once_with("https://www.derstandard.at/story/2/slug")
        self.assertEqual(state["2"], {"last_seen": "2026-11-28", "path": KI_PATH, "section": KI})
        self.assertEqual(state["1"]["last_seen"], "2026-11-28")

    def test_entries_of_earlier_versions_are_looked_up_again(self) -> None:
        state: bf.State = {"1": {"section": KI, "ressort": "Wissenschaft"}}
        with mock.patch.object(
            bf, "fetch", return_value=page(KI_PATH, "A - KI - derStandard.at › W")
        ):
            bf.update_sections(state, items(ITEM_A), TODAY)
        self.assertEqual(state["1"], {"last_seen": "2026-11-28", "path": KI_PATH, "section": "KI"})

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
        self.assertNotIn("path", state["1"])

    def test_counts_lookups_and_failures(self) -> None:
        pages = [page("w/ki"), http.client.IncompleteRead(b""), page(None)]
        with (
            mock.patch.object(bf, "fetch", side_effect=pages),
            self.assertLogs(bf.log, "WARNING") as logs,
        ):
            counts = bf.update_sections({}, items(ITEM_A, ITEM_B, ITEM_C), TODAY)
        self.assertEqual(counts, (3, 2))
        self.assertEqual(len(logs.records), 2)

    def test_forget_old(self) -> None:
        old = {"last_seen": "2026-10-01"}
        state: bf.State = {"1": dict(old), "2": {"last_seen": "2026-11-20"}, "3": dict(old)}
        bf.forget_old(state, TODAY, keep=frozenset({"3"}))
        self.assertEqual(list(state), ["2", "3"])


class FetchTest(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.object(bf, "RETRY_BACKOFF_SECONDS", 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fetch(self, *outcomes: object) -> tuple[bytes | Exception, int]:
        """Fetch with the given outcomes of the attempts; return the result or the
        exception, and the number of attempts."""
        response = mock.MagicMock()
        response.__enter__.return_value.read.side_effect = outcomes
        with mock.patch.object(bf.urllib.request, "urlopen", return_value=response) as urlopen:
            try:
                return bf.fetch("https://x.io"), urlopen.call_count
            except Exception as error:
                return error, urlopen.call_count

    def test_retries_transient_errors(self) -> None:
        for error in (
            urllib.error.URLError("down"),
            TimeoutError(),
            ConnectionResetError(),
            http.client.RemoteDisconnected(),
            http.client.IncompleteRead(b"abc"),
            urllib.error.HTTPError("https://x.io", 503, "busy", {}, None),
        ):
            with self.subTest(error=error), self.assertLogs(bf.log, "WARNING"):
                self.assertEqual(self.fetch(error, b"ok"), (b"ok", 2))

    def test_gives_up_after_the_last_attempt(self) -> None:
        with self.assertLogs(bf.log, "WARNING"):
            error, attempts = self.fetch(*[ConnectionResetError()] * (bf.RETRIES + 1))
        self.assertIsInstance(error, ConnectionResetError)
        self.assertEqual(attempts, bf.RETRIES)

    def test_does_not_retry_client_errors(self) -> None:
        error, attempts = self.fetch(urllib.error.HTTPError("https://x.io", 404, "", {}, None))
        self.assertIsInstance(error, urllib.error.HTTPError)
        self.assertEqual(attempts, 1)


def feed(**overrides: object) -> bf.Feed:
    return dataclasses.replace(FEED, **overrides)


class FeedTest(unittest.TestCase):
    def test_needs_exactly_one_of_paths_or_other(self) -> None:
        with self.assertRaises(ValueError):
            feed(paths=())
        with self.assertRaises(ValueError):
            feed(other=True)
        self.assertTrue(feed(paths=(), other=True).other)

    def test_paths_must_be_section_paths(self) -> None:
        for bad in ("", "w/", "/w", "W/ki", "w//ki", "w/k i"):
            with self.subTest(path=bad), self.assertRaises(ValueError):
                feed(paths=(bad,))

    def test_matches_its_paths_and_everything_below(self) -> None:
        zeit = feed(paths=("w/zeit", "w/blog-a"))
        for path in ("w/zeit", "w/zeit/archaeologie", "w/zeit/a/b"):
            with self.subTest(path=path):
                self.assertEqual(zeit.match(path), len("w/zeit"))
        self.assertEqual(zeit.match("w/blog-a"), len("w/blog-a"))
        for path in ("w", "w/zeitgeschichte", "x/zeit", "w/blog-b", None):
            with self.subTest(path=path):
                self.assertEqual(zeit.match(path), 0)

    def test_most_specific_feed_owns_an_article(self) -> None:
        zeit = feed(slug="w/zeit", paths=("w/zeit",))
        archaeology = feed(slug="w/archaeologie", paths=("w/zeit/archaeologie",))
        elsewhere = feed(slug="v/zeit", source="https://other", paths=("w/zeit/archaeologie/x",))
        feeds = [zeit, archaeology, elsewhere]
        source = zeit.source
        self.assertIs(bf.owner(feeds, source, "w/zeit/archaeologie/x"), archaeology)
        self.assertIs(bf.owner(feeds, source, "w/zeit/geschichte"), zeit)
        self.assertIsNone(bf.owner(feeds, source, "w/natur"))
        self.assertIsNone(bf.owner(feeds, source, None))

    def test_slug_must_be_url_safe(self) -> None:
        for bad in ("ki", "Klima/ki", "w/ki.xml", "/ki", "wissenschaft/", "a//b", "../x"):
            with self.subTest(slug=bad), self.assertRaises(ValueError):
                feed(slug=bad)
        self.assertEqual(feed(slug="wissenschaft/ki").slug, "wissenschaft/ki")


class SelectItemsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.source = items(ITEM_A, ITEM_B, ITEM_C, item_xml(4, "D", "Thu, 26 Nov 2026 09:00:00 Z"))
        self.state: bf.State = {
            "1": {"path": "w/ki/chatbots"},
            "2": {"path": "w/natur"},
            "3": {"attempts": 1},  # lookup pending
            "4": {"attempts": bf.MAX_LOOKUP_ATTEMPTS},  # lookup given up
        }
        self.other = feed(slug="w/other", paths=(), other=True)

    def ids(self, selected: list[ET.Element]) -> list[str | None]:
        return [bf.article_id(i) for i in selected]

    def test_section_feed(self) -> None:
        selected = bf.select_items(FEED, [FEED, self.other], self.source, self.state)
        self.assertEqual(self.ids(selected), ["1"])

    def test_other_feed_gets_uncovered_and_given_up_articles(self) -> None:
        selected = bf.select_items(self.other, [FEED, self.other], self.source, self.state)
        self.assertEqual(self.ids(selected), ["2", "4"])

    def test_other_feed_ignores_section_feeds_of_other_sources(self) -> None:
        web_ki = feed(slug="web/ki", source="https://www.derstandard.at/rss/web")
        selected = bf.select_items(self.other, [web_ki, self.other], self.source, self.state)
        self.assertEqual(self.ids(selected), ["1", "2", "4"])

    def test_article_goes_to_one_feed_only(self) -> None:
        zeit = feed(slug="w/zeit", paths=("w",))
        feeds = [FEED, zeit, self.other]
        selected = {
            f.slug: self.ids(bf.select_items(f, feeds, self.source, self.state)) for f in feeds
        }
        self.assertEqual(selected, {"w/ki": ["1"], "w/zeit": ["2"], "w/other": ["4"]})

    def test_taken_elsewhere(self) -> None:
        zeit = feed(slug="w/zeit", paths=("w",))
        feeds = [FEED, zeit, self.other]
        self.assertEqual(bf.taken_elsewhere(FEED, feeds, self.state), {"2"})
        self.assertEqual(bf.taken_elsewhere(zeit, feeds, self.state), {"1"})
        self.assertEqual(bf.taken_elsewhere(self.other, feeds, self.state), {"1", "2"})

    def test_log_uncovered_counts_section_paths(self) -> None:
        selected = bf.select_items(self.other, [FEED, self.other], self.source, self.state)
        with self.assertLogs(bf.log, "INFO") as logs:
            bf.log_uncovered(self.other, selected, self.state)
        self.assertEqual(
            logs.output, ["INFO:build_feeds:w/other: section paths: (unknown) (1), w/natur (1)"]
        )


class UpdateFeedTest(unittest.TestCase):
    def setUp(self) -> None:
        self.docs = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def feed_ids(self, slug: str = "w/ki") -> list[str | None]:
        path = self.docs / f"{slug}.xml"
        return [bf.article_id(i) for i in bf.parse_items(path.read_bytes())]

    def test_writes_feed(self) -> None:
        self.assertTrue(bf.update_feed(FEED, "https://x.io", items(ITEM_C, ITEM_A), self.docs))
        self.assertEqual(self.feed_ids(), ["1", "3"])
        root = ET.parse(self.docs / "w/ki.xml").getroot()
        self.assertEqual(root.findtext("channel/title"), "T")
        self.assertEqual(
            root.find(f"channel/{{{bf.ATOM_NS}}}link").get("href"), "https://x.io/w/ki.xml"
        )

    def test_deeper_slug(self) -> None:
        nested = feed(slug="w/ki/extra")
        bf.update_feed(nested, "https://x.io", items(ITEM_A), self.docs)
        self.assertEqual(self.feed_ids("w/ki/extra"), ["1"])

    def test_unchanged_feed_is_not_rewritten(self) -> None:
        bf.update_feed(FEED, "https://x.io", items(ITEM_A, ITEM_C), self.docs)
        before = (self.docs / "w/ki.xml").read_bytes()
        self.assertFalse(bf.update_feed(FEED, "https://x.io", items(ITEM_A, ITEM_C), self.docs))
        self.assertEqual((self.docs / "w/ki.xml").read_bytes(), before)

    def test_changed_settings_rewrite_the_feed(self) -> None:
        bf.update_feed(FEED, "https://x.io", items(ITEM_A), self.docs)
        renamed = feed(title="New title")
        self.assertTrue(bf.update_feed(renamed, "https://x.io", items(ITEM_A), self.docs))
        root = ET.parse(self.docs / "w/ki.xml").getroot()
        self.assertEqual(root.findtext("channel/title"), "New title")
        self.assertEqual(self.feed_ids(), ["1"])

    def test_drops_old_articles_taken_by_another_feed(self) -> None:
        bf.update_feed(FEED, "https://x.io", items(ITEM_A, ITEM_C), self.docs)
        bf.update_feed(FEED, "https://x.io", items(ITEM_B), self.docs, drop=frozenset({"1"}))
        self.assertEqual(self.feed_ids(), ["2", "3"])

    def test_keeps_articles_that_left_the_source(self) -> None:
        bf.update_feed(FEED, "https://x.io", items(ITEM_A), self.docs)
        bf.update_feed(FEED, "https://x.io", items(ITEM_C), self.docs)
        self.assertEqual(self.feed_ids(), ["1", "3"])

    def test_media_namespace_survives_round_trip(self) -> None:
        bf.update_feed(FEED, "https://x.io", items(ITEM_A), self.docs)
        text = (self.docs / "w/ki.xml").read_text("utf-8")
        self.assertIn(f'xmlns:media="{MEDIA_NS}"', text)
        self.assertIn("<media:content", text)


DEPARTMENTS = {
    "w": bf.Department("W", "https://www.derstandard.at/rss/wissenschaft"),
    "v": bf.Department("V", "https://www.derstandard.at/rss/v"),
}


def config(*feeds: bf.Feed) -> bf.Config:
    return bf.Config(site_url="https://x.io", departments=DEPARTMENTS, feeds=list(feeds))


OTHER = feed(slug="w/other", name="Rest", paths=(), other=True)
TECH = feed(
    slug="v/tech", name="Technik & <Co>", paths=("v/technik",), link="https://e.org/?a=1&b=2"
)


class ConfigTest(unittest.TestCase):
    def test_department_must_be_listed(self) -> None:
        with self.assertRaisesRegex(ValueError, "x.*departments"):
            config(feed(slug="x/ki"))
        with self.assertRaisesRegex(ValueError, "x.*departments"):
            bf.feed_from_config({"slug": "x/ki", "name": "KI", "path": "x/ki"}, DEPARTMENTS)

    def test_a_path_belongs_to_one_feed_per_source(self) -> None:
        with self.assertRaisesRegex(ValueError, "'w/ki' is taken by 'w/ki'"):
            config(FEED, feed(slug="w/ki2"))
        config(FEED, feed(slug="v/ki", source="https://other"))

    def test_departments_without_feeds_are_unsplit(self) -> None:
        self.assertEqual(config(FEED).unsplit(), ["v"])
        self.assertEqual(config(FEED, TECH).unsplit(), [])

    def test_groups_by_department_in_department_order(self) -> None:
        groups = config(TECH, FEED, OTHER).by_department()
        self.assertEqual(list(groups), ["w", "v"])
        self.assertEqual(groups["w"], [FEED, OTHER])
        self.assertEqual(list(config(TECH).by_department()), ["v"])

    def test_feed_settings_follow_from_department_and_name(self) -> None:
        ki = bf.feed_from_config({"slug": "w/ki", "name": "KI", "path": "w/k-i"}, DEPARTMENTS)
        self.assertEqual(ki.title, "KI · derStandard W (inoffiziell)")
        self.assertEqual(ki.description, "Inoffizieller Feed der derStandard-Rubrik W › KI.")
        self.assertEqual(ki.link, "https://www.derstandard.at/w/k-i")
        self.assertEqual(ki.source, "https://www.derstandard.at/rss/wissenschaft")
        self.assertEqual(ki.paths, ("w/k-i",))
        self.assertEqual(ki.max_items, bf.MAX_ITEMS)

    def test_catch_all_feed_settings(self) -> None:
        rest = bf.feed_from_config({"slug": "w/rest", "name": "R", "other": True}, DEPARTMENTS)
        self.assertTrue(rest.other)
        self.assertEqual(rest.link, "https://www.derstandard.at/w")
        self.assertIn("in keinem anderen W-Feed", rest.description)

    def test_path_list_and_link(self) -> None:
        entry = {"slug": "w/b", "name": "B", "path": ["w/a", "w/b"], "link": "https://e.org"}
        blogs = bf.feed_from_config(entry, DEPARTMENTS)
        self.assertEqual((blogs.paths, blogs.link), (("w/a", "w/b"), "https://e.org"))

    def test_unknown_keys_are_rejected(self) -> None:
        entry = {"slug": "w/ki", "name": "KI", "path": "w/ki", "section": "KI"}
        with self.assertRaisesRegex(ValueError, "section"):
            bf.feed_from_config(entry, DEPARTMENTS)

    def test_repository_config_is_valid(self) -> None:
        loaded = bf.load_config(Path(bf.__file__).with_name("feeds.toml"))
        self.assertTrue(loaded.feeds)
        slugs = [f.slug for f in loaded.feeds]
        self.assertEqual(len(slugs), len(set(slugs)))
        for key, feeds in loaded.by_department().items():
            with self.subTest(department=key):
                self.assertEqual(sum(f.other for f in feeds), 1)
                # A feed outside its department's section would get almost nothing.
                for f in feeds:
                    self.assertTrue(all(p.split("/")[0] == key for p in f.paths), f.slug)


class FeedListTest(unittest.TestCase):
    def setUp(self) -> None:
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "feed-list.json"

    def test_date_changes_only_with_the_list(self) -> None:
        later = TODAY + dt.timedelta(days=5)
        self.assertEqual(bf.update_feed_list(self.path, config(FEED, OTHER), TODAY), TODAY)
        self.assertEqual(bf.update_feed_list(self.path, config(FEED, OTHER), later), TODAY)
        self.assertEqual(bf.update_feed_list(self.path, config(OTHER, FEED), later), TODAY)
        self.assertEqual(bf.update_feed_list(self.path, config(FEED, TECH), later), later)
        # Dropping V's only feed leaves V with its official feed: also a change.
        latest = later + dt.timedelta(days=1)
        self.assertEqual(bf.update_feed_list(self.path, config(FEED), latest), latest)

    def test_german_date(self) -> None:
        self.assertEqual(bf.german_date(dt.date(2027, 1, 7)), "7. Jänner 2027")
        self.assertEqual(bf.german_date(dt.date(2026, 12, 3)), "3. Dezember 2026")


class PagesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.config = config(FEED, OTHER, TECH)
        self.index = bf.render_index(self.config, bf.INDEX_TEMPLATE.read_text("utf-8"), TODAY)

    def test_index_lists_every_feed(self) -> None:
        for slug in ("w/ki", "w/other", "v/tech"):
            url = f"https://x.io/{slug}.xml"
            department, name = slug.split("/")
            shown = (
                f"https://<span>x.io</span>/<wbr><span>{department}</span>/<wbr>"
                f"<span>{name}.xml</span>"
            )
            with self.subTest(slug=slug):
                self.assertIn(f'<code><a href="{url}">{shown}</a></code>', self.index)
                self.assertIn(f'data-copy="{url}"', self.index)
                self.assertIn(f'type="application/rss+xml" title="T" href="{url}"', self.index)
        self.assertIn(f'href="{bf.OPML_FILE}" download', self.index)

    def test_index_has_a_checkbox_per_feed_and_department(self) -> None:
        for slug in ("w/ki", "w/other", "v/tech"):
            with self.subTest(slug=slug):
                self.assertIn(f'class="pick" value="https://x.io/{slug}.xml"', self.index)
        self.assertEqual(self.index.count('class="pick-all"'), 2)
        # The selection is cut from the full OPML file, so the page must point to it.
        self.assertIn(f'id="selection-download" data-opml="{bf.OPML_FILE}"', self.index)

    def test_index_offers_official_feeds_of_unsplit_departments(self) -> None:
        index = bf.render_index(config(FEED, OTHER), bf.INDEX_TEMPLATE.read_text("utf-8"), TODAY)
        self.assertIn('<li><a href="#v">V</a></li>', self.index)
        self.assertIn('<li><a href="#weitere">Weitere Ressorts</a></li>', index)
        self.assertIn('<section class="department" id="weitere">', index)
        self.assertIn('class="pick" value="https://www.derstandard.at/rss/v"', index)
        self.assertIn('<a href="https://www.derstandard.at/v">V</a>', index)
        self.assertIn(f'<a href="{bf.NEWSROOM}">', index)
        self.assertNotIn('id="weitere"', self.index)  # every department has feeds

    def test_index_jumps_to_departments_and_dates_the_list(self) -> None:
        self.assertIn('<li><a href="#w">W</a></li>\n    <li><a href="#v">V</a></li>', self.index)
        self.assertIn('<section class="department" id="w">', self.index)
        self.assertIn("zuletzt geändert am 28. November 2026.", self.index)

    def test_index_groups_and_explains_catch_all(self) -> None:
        self.assertLess(self.index.index("<h2>W</h2>"), self.index.index("<h2>V</h2>"))
        self.assertEqual(self.index.count("in keinem anderen W-Feed"), 1)
        self.assertIn('<a href="https://www.derstandard.at/rss/wissenschaft">', self.index)
        self.assertIn("außer Liveberichten und Foren; die gibt es im <a href=", self.index)

    def test_index_has_media_law_disclosure(self) -> None:
        # Required on every Austrian website (§ 25 MedienG); keep it on the page.
        self.assertIn("Offenlegung gemäß § 25 Mediengesetz", self.index)
        self.assertIn("Medieninhaber: Christopher Lepenik, Wien", self.index)

    def test_index_escapes_config_values(self) -> None:
        self.assertIn("Technik &amp; &lt;Co&gt;", self.index)
        self.assertIn('href="https://e.org/?a=1&amp;b=2"', self.index)
        self.assertNotIn("<Co>", self.index)

    def test_opml(self) -> None:
        opml = ET.fromstring(bf.render_opml(self.config))
        self.assertEqual(opml.get("version"), "2.0")
        folders = opml.findall("body/outline")
        self.assertEqual([f.get("text") for f in folders], ["derStandard W", "derStandard V"])
        tech = folders[1].find("outline")
        self.assertEqual(tech.get("type"), "rss")
        self.assertEqual(tech.get("xmlUrl"), "https://x.io/v/tech.xml")
        self.assertEqual(tech.get("htmlUrl"), "https://e.org/?a=1&b=2")

    def test_opml_lists_official_feeds_of_unsplit_departments(self) -> None:
        folders = ET.fromstring(bf.render_opml(config(FEED))).findall("body/outline")
        self.assertEqual(folders[-1].get("text"), "derStandard (offizielle Feeds)")
        official = folders[-1].find("outline")
        self.assertEqual(official.get("text"), "derStandard V")
        self.assertEqual(official.get("xmlUrl"), "https://www.derstandard.at/rss/v")

    def test_pages_are_only_rewritten_when_config_changes(self) -> None:
        docs = Path(self.enterContext(tempfile.TemporaryDirectory()))
        template = bf.INDEX_TEMPLATE.read_text("utf-8")
        bf.update_pages(self.config, docs, template, TODAY)
        index = docs / "index.html"
        self.assertFalse(bf.write_if_changed(index, index.read_bytes()))
        with self.assertLogs(bf.log, "INFO") as logs:
            bf.update_pages(config(FEED), docs, template, TODAY)
        self.assertEqual(len(logs.records), 2)
        self.assertNotIn("v/tech", index.read_text("utf-8"))


class RunTest(unittest.TestCase):
    def test_end_to_end(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "feeds.toml").write_text(
            'site_url = "https://x.io"\n'
            '[departments.w]\nname = "W"\nsource = "https://src"\n'
            '[[feed]]\nslug = "w/ki"\nname = "KI"\npath = "w/ki"\n'
            '[[feed]]\nslug = "w/other"\nname = "O"\nother = true\n',
            "utf-8",
        )
        pages = {
            "https://src": source_xml(ITEM_A, ITEM_B),
            "https://www.derstandard.at/story/1/slug": page("w/ki/chatbots"),
            "https://www.derstandard.at/story/2/slug": page(
                "w/natur", "B - Natur - derStandard.at › W"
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
        index = (paths.docs / "index.html").read_text("utf-8")
        self.assertIn("https://x.io/w/ki.xml", index)
        self.assertIn("zuletzt geändert am 28. November 2026", index)
        self.assertTrue((paths.docs / bf.OPML_FILE).exists())
        self.assertTrue(paths.feed_list.exists())


class RunFailureTest(unittest.TestCase):
    """Two departments, W (articles 1 and 2) and V (articles 11 to 13)."""

    def setUp(self) -> None:
        self.paths = bf.Paths.under(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.configure("")
        broken = [item_xml(i, "V", "Fri, 27 Nov 2026 10:00:00 Z") for i in (11, 12, 13)]
        self.pages = {
            "https://w": source_xml(ITEM_A, ITEM_B),
            "https://v": source_xml(*broken),
            **{self.url(i): page("w/zeit/alt") for i in (1, 2)},
            **{self.url(i): page(None) for i in (11, 12, 13)},
        }
        self.enterContext(mock.patch.object(bf, "PAUSE_SECONDS", 0))
        self.enterContext(mock.patch.object(bf, "fetch", side_effect=self.fetch))
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)

    def url(self, story_id: int) -> str:
        return f"https://www.derstandard.at/story/{story_id}/slug"

    def fetch(self, url: str) -> bytes:
        if url not in self.pages:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        return self.pages[url]

    def configure(self, extra: str) -> None:
        text = 'site_url = "https://x.io"\n'
        for key in ("w", "v"):
            text += f'[departments.{key}]\nname = "{key}"\nsource = "https://{key}"\n'
        for key in ("w", "v"):
            text += f'[[feed]]\nslug = "{key}/other"\nname = "O"\nother = true\n'
        self.paths.config.write_text(text + extra, "utf-8")

    def feed_ids(self, slug: str) -> list[str | None]:
        return [
            bf.article_id(i) for i in bf.parse_items((self.paths.docs / f"{slug}.xml").read_bytes())
        ]

    def test_failing_lookups_of_one_department_do_not_stop_the_run(self) -> None:
        for story_id in range(1, bf.MAX_LOOKUP_ATTEMPTS + 1):  # W has news in every run
            news = item_xml(story_id, "W", "Sat, 28 Nov 2026 10:00:00 Z")
            self.pages["https://w"] = source_xml(news)
            self.pages[self.url(story_id)] = page("w/zeit/alt")
            self.assertEqual(bf.run(self.paths, TODAY), [])
        self.assertCountEqual(self.feed_ids("w/other"), ["1", "2", "3"])
        # Given up: V's articles go to its catch-all feed.
        self.assertCountEqual(self.feed_ids("v/other"), ["11", "12", "13"])

    def test_failing_retries_alone_do_not_stop_the_run(self) -> None:
        for _ in range(bf.MAX_LOOKUP_ATTEMPTS):  # no news after the first run
            bf.run(self.paths, TODAY)
        self.assertCountEqual(self.feed_ids("v/other"), ["11", "12", "13"])

    def test_all_lookups_failing_saves_nothing(self) -> None:
        for i in (1, 2):
            self.pages[self.url(i)] = page(None)
        with self.assertRaises(bf.LookupFailedError):
            bf.run(self.paths, TODAY)
        self.assertFalse(self.paths.state.exists())
        self.assertFalse(self.paths.docs.exists())

    def test_unreadable_source_skips_only_its_department(self) -> None:
        bf.run(self.paths, TODAY)
        before = (self.paths.docs / "v/other.xml").read_bytes()
        news = item_xml(3, "W", "Sat, 28 Nov 2026 11:00:00 Z")
        self.pages.update({"https://w": source_xml(news), self.url(3): page("w/x")})
        for label, broken in (("404", None), ("no XML", b"<html>"), ("no RSS", b"<rss/>")):
            with self.subTest(label):
                self.pages.pop("https://v", None)
                if broken is not None:
                    self.pages["https://v"] = broken
                self.assertEqual(bf.run(self.paths, TODAY), ["https://v"])
                self.assertEqual((self.paths.docs / "v/other.xml").read_bytes(), before)
                self.assertEqual(self.feed_ids("w/other"), ["3", "2", "1"])

    def test_exit_codes(self) -> None:
        for outcome, code in (
            ([], 0),
            (["https://v"], bf.EXIT_DEPARTMENTS_SKIPPED),
            (bf.LookupFailedError("x"), bf.EXIT_NOTHING_SAVED),
        ):
            with (
                self.subTest(code=code),
                mock.patch.object(bf, "run", side_effect=[outcome]),
                mock.patch.object(bf.logging, "basicConfig"),
            ):
                self.assertEqual(bf.main(), code)

    def test_new_feed_takes_over_long_published_articles(self) -> None:
        bf.run(self.paths, TODAY)
        self.pages["https://w"] = source_xml()  # articles 1 and 2 left the source
        later = TODAY + dt.timedelta(days=bf.FORGET_AFTER_DAYS + 10)
        bf.run(self.paths, later)
        self.assertCountEqual(self.feed_ids("w/other"), ["1", "2"])
        self.configure('[[feed]]\nslug = "w/zeit"\nname = "Z"\npath = "w/zeit"\n')
        bf.run(self.paths, later)
        self.assertEqual(self.feed_ids("w/other"), [])
        self.assertCountEqual(self.feed_ids("w/zeit"), ["1", "2"])
        before = (self.paths.docs / "w/zeit.xml").read_bytes()
        bf.run(self.paths, later)
        self.assertEqual((self.paths.docs / "w/zeit.xml").read_bytes(), before)

    def test_current_version_of_a_moved_article_wins(self) -> None:
        bf.run(self.paths, TODAY)
        self.pages["https://w"] = source_xml(ITEM_A.replace("Teaser 1", "Edited teaser"))
        self.configure('[[feed]]\nslug = "w/zeit"\nname = "Z"\npath = "w/zeit"\n')
        bf.run(self.paths, TODAY)
        moved = bf.parse_items((self.paths.docs / "w/zeit.xml").read_bytes())
        teasers = {bf.article_id(item): item.findtext("description") for item in moved}
        self.assertEqual(teasers, {"1": "Edited teaser", "2": "Teaser 2"})


if __name__ == "__main__":
    unittest.main()
