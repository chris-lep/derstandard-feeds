#!/usr/bin/env python3
"""Build section-filtered RSS feeds from derStandard's official RSS feeds.

For every feed in feeds.toml:
  1. read the official source feed,
  2. look up the section path of each article not seen before (from the
     article page) and remember it in state/sections.json,
  3. merge the matching articles into docs/<slug>.xml, newest first.
Then write the landing page (docs/index.html) and an OPML file listing all feeds.

Items are copied unchanged from the official feed. A feed file is only
rewritten when its items change, so runs without news produce no diff. The
landing page and the OPML file depend only on feeds.toml, the page template and
the date the list of feeds last changed (state/feed-list.json).
Standard library only (Python 3.11+).
"""

from __future__ import annotations

import collections
import copy
import datetime as dt
import email.utils
import html
import http.client
import json
import logging
import re
import string
import sys
import time
import tomllib
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("build_feeds")

VERSION = "1.2.0"  # also in pyproject.toml; see "Releases" in README.md
REPO_URL = "https://github.com/chris-lep/derstandard-feeds"
SITE = "https://www.derstandard.at"
NEWSROOM = f"{SITE}/rss"  # derStandard's feed of all departments
USER_AGENT = f"derstandard-feeds/{VERSION} (+{REPO_URL})"
TIMEOUT_SECONDS = 30
RETRIES = 3  # attempts per request for transient errors (network, HTTP 5xx)
RETRY_BACKOFF_SECONDS = 5.0  # doubled after every failed attempt
PAUSE_SECONDS = 1.0  # between article page requests, to be polite
MAX_LOOKUP_ATTEMPTS = 3  # runs in which an article's section may fail before we give up
FORGET_AFTER_DAYS = 30  # forget articles that left the source feeds this long ago (see forget_old)
MIN_LOOKUPS_TO_JUDGE = 3  # with fewer lookups, all of them failing may be chance
MAX_ITEMS = 50  # per feed

EXIT_NOTHING_SAVED = 1
EXIT_DEPARTMENTS_SKIPPED = 3  # the rest is up to date; see update-feeds.yml

UNSPLIT_ANCHOR = "weitere"  # landing page section of the departments without feeds
UNSPLIT_HEADING = "Weitere Ressorts"
LIVE = "live"  # department of the live blogs and forums, which no feed here takes
INDEX_TEMPLATE = Path(__file__).resolve().parent / "templates" / "index.html"
OPML_FILE = "derstandard-feeds.opml"  # below docs/; also the name of the downloaded file

ATOM_NS = "http://www.w3.org/2005/Atom"
ET.register_namespace("media", "http://search.yahoo.com/mrss/")
ET.register_namespace("atom", ATOM_NS)

# Path of a feed below docs/, without .xml: "<department>/<name>[/...]".
SLUG = re.compile(r"[a-z0-9-]+(/[a-z0-9-]+)+")
# derStandard's section path of an article, e.g. "sport/fussball/premierleague".
SECTION_PATH = re.compile(r"[a-z0-9-]+(/[a-z0-9-]+)*")
STORY_ID = re.compile(r"/story/(\d+)/")
HTML_TITLE = re.compile(r"<title>(.*?)</title>", re.S | re.I)
# The section path in an article page; also used by derStandard's analytics.
TAXONOMY = re.compile(r'<meta\s+name="cXenseParse:taxonomy"\s+content="([^"]*)"', re.I)
# "<headline> - <section> - derStandard.at › <ressort>". The headline may
# contain " - " itself, so the greedy first group leaves the last segment
# before "derStandard.at" as the section.
TITLE_PARTS = re.compile(
    r"^(?P<headline>.*) - (?P<section>.+?) - derStandard\.at\s*›\s*(?P<ressort>.+)$", re.S
)
GERMAN_MONTHS = [
    "Jänner",
    "Februar",
    "März",
    "April",
    "Mai",
    "Juni",
    "Juli",
    "August",
    "September",
    "Oktober",
    "November",
    "Dezember",
]

# What a request can raise: URLError, HTTPError, timeouts and connection resets are
# OSErrors; a response cut short (IncompleteRead) is an HTTPException.
NETWORK_ERRORS = (OSError, http.client.HTTPException)

State = dict[str, dict]


class LookupFailedError(RuntimeError):
    """Every article lookup of a run failed: something systematic is wrong."""


@dataclass(frozen=True)
class Paths:
    config: Path
    state: Path
    feed_list: Path
    docs: Path

    @classmethod
    def under(cls, root: Path) -> Paths:
        state = root / "state"
        return cls(
            root / "feeds.toml", state / "sections.json", state / "feed-list.json", root / "docs"
        )


@dataclass(frozen=True)
class Feed:
    """One output feed. Set exactly one of `paths` or `other`.

    A section feed takes the articles in any of its section `paths` or below,
    unless a feed with a longer matching path takes them (see `owner`).
    `other = True` makes a catch-all feed: every article of its source that no
    section feed with the same source takes.
    """

    slug: str
    name: str
    title: str
    description: str
    link: str
    source: str
    paths: tuple[str, ...] = ()
    other: bool = False
    max_items: int = MAX_ITEMS

    def __post_init__(self) -> None:
        if not SLUG.fullmatch(self.slug):
            raise ValueError(f"feed {self.slug!r}: slug must look like 'department/name'")
        if bool(self.paths) == self.other:
            raise ValueError(f"feed {self.slug!r}: set either `path` or `other = true`")
        for path in self.paths:
            if not SECTION_PATH.fullmatch(path):
                raise ValueError(f"feed {self.slug!r}: bad path {path!r}")

    @property
    def department(self) -> str:
        return self.slug.split("/", 1)[0]

    def match(self, section_path: str | None) -> int:
        """Length of the longest of this feed's paths that contains `section_path`
        (the path itself or one above it), 0 if none does."""
        if section_path is None:
            return 0
        return max(
            (
                len(path)
                for path in self.paths
                if section_path == path or section_path.startswith(path + "/")
            ),
            default=0,
        )


def owner(feeds: list[Feed], source: str, section_path: str | None) -> Feed | None:
    """The section feed of `source` that takes an article: the one with the most
    specific matching path, so "wissenschaft/zeit/archaeologie" goes to Archäologie
    and not also to Zeit. None if no section feed matches."""
    best, best_length = None, 0
    for feed in feeds:
        if feed.source == source and not feed.other:
            length = feed.match(section_path)
            if length > best_length:
                best, best_length = feed, length
    return best


@dataclass(frozen=True)
class Department:
    name: str  # display name
    source: str  # the official RSS feed


@dataclass(frozen=True)
class Config:
    site_url: str
    departments: dict[str, Department]  # keyed by the first part of the slugs
    feeds: list[Feed]

    def __post_init__(self) -> None:
        seen: dict[tuple[str, str], str] = {}  # (source, path) -> slug
        for feed in self.feeds:
            if feed.department not in self.departments:
                raise ValueError(f"feed {feed.slug!r}: add {feed.department!r} to [departments]")
            for path in feed.paths:
                if (feed.source, path) in seen:
                    other = seen[feed.source, path]
                    raise ValueError(f"feed {feed.slug!r}: path {path!r} is taken by {other!r}")
                seen[feed.source, path] = feed.slug

    def by_department(self) -> dict[str, list[Feed]]:
        """Feeds grouped by department, departments in config order, then feeds."""
        groups: dict[str, list[Feed]] = {key: [] for key in self.departments}
        for feed in self.feeds:
            groups[feed.department].append(feed)
        return {key: feeds for key, feeds in groups.items() if feeds}

    def unsplit(self) -> list[str]:
        """Departments without feeds of their own: the page and the OPML file offer
        their official feed instead."""
        split = {feed.department for feed in self.feeds}
        return [key for key in self.departments if key not in split]


FEED_KEYS = {"slug", "name", "path", "other", "link"}


def feed_from_config(entry: dict, departments: dict[str, Department]) -> Feed:
    """A feed from its [[feed]] block. Title, description, link and source follow from
    the department, the name and the path."""
    slug, name = entry["slug"], entry["name"]
    if unknown := set(entry) - FEED_KEYS:
        raise ValueError(f"feed {slug!r}: unknown keys {sorted(unknown)}")
    key = slug.split("/", 1)[0]
    if key not in departments:
        raise ValueError(f"feed {slug!r}: add {key!r} to [departments]")
    department = departments[key]
    path = entry.get("path", ())
    paths = (path,) if isinstance(path, str) else tuple(path)
    other = entry.get("other", False)
    if other:
        description = (
            f"Inoffizieller Feed: Artikel des derStandard-Ressorts {department.name}, "
            f"die in keinem anderen {department.name}-Feed dieses Projekts landen."
        )
    else:
        description = f"Inoffizieller Feed der derStandard-Rubrik {department.name} › {name}."
    return Feed(
        slug=slug,
        name=name,
        title=f"{name} · derStandard {department.name} (inoffiziell)",
        description=description,
        link=entry.get("link", f"{SITE}/{paths[0] if paths else key}"),
        source=department.source,
        paths=paths,
        other=other,
    )


def load_config(path: Path) -> Config:
    config = tomllib.loads(path.read_text("utf-8"))
    departments = {key: Department(**value) for key, value in config["departments"].items()}
    return Config(
        site_url=config["site_url"],
        departments=departments,
        feeds=[feed_from_config(entry, departments) for entry in config["feed"]],
    )


# --- network -----------------------------------------------------------------


def fetch(url: str) -> bytes:
    """GET a URL, retrying transient errors with exponential backoff."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    delay = RETRY_BACKOFF_SECONDS
    for attempt in range(1, RETRIES + 1):
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            if error.code < 500 or attempt == RETRIES:
                raise
            log.warning("%s: HTTP %s, retrying in %.0f s", url, error.code, delay)
        except NETWORK_ERRORS as error:
            if attempt == RETRIES:
                raise
            log.warning("%s: %r, retrying in %.0f s", url, error, delay)
        time.sleep(delay)
        delay *= 2
    raise AssertionError("unreachable")


# --- parsing -----------------------------------------------------------------


def strip_whitespace(element: ET.Element) -> ET.Element:
    """Remove indentation so items compare equal however they were formatted."""
    for node in element.iter():
        if node.text is not None and not node.text.strip():
            node.text = None
        if node.tail is not None and not node.tail.strip():
            node.tail = None
    element.tail = None
    return element


def parse_items(xml: bytes) -> list[ET.Element]:
    channel = ET.fromstring(xml).find("channel")
    if channel is None:
        raise ValueError("RSS document has no <channel>")
    return [strip_whitespace(item) for item in channel.findall("item")]


def article_id(item: ET.Element) -> str | None:
    """The story ID, or None for live blogs and forums (/jetzt/livebericht/...),
    whose title changes with every update: they go to no feed."""
    match = STORY_ID.search(item.findtext("link") or "")
    return match.group(1) if match else None


def article_url(item: ET.Element) -> str:
    """The article link without query parameters (drops the ?ref=rss tracking tag)."""
    return (item.findtext("link") or "").split("?")[0]


def published(item: ET.Element) -> dt.datetime:
    try:
        return email.utils.parsedate_to_datetime(item.findtext("pubDate") or "")
    except (TypeError, ValueError):
        return dt.datetime.min.replace(tzinfo=dt.UTC)


def parse_article(page: str) -> tuple[str, str] | None:
    """Return (section path, section name) from an article page, or None if the page
    names no section path.

    The path ("wissenschaft/zeit/archaeologie") decides which feeds an article goes
    to. The name ("Archäologie", from the <title>) only makes the state and the log
    readable; it is "" if the title has none.
    """
    match = TAXONOMY.search(page)
    path = html.unescape(match.group(1)).strip().strip("/").lower() if match else ""
    if not SECTION_PATH.fullmatch(path):
        return None
    match = HTML_TITLE.search(page)
    parts = TITLE_PARTS.match(html.unescape(match.group(1)).strip()) if match else None
    return path, parts["section"].strip() if parts else ""


# --- state -------------------------------------------------------------------


def load_state(path: Path) -> State:
    return json.loads(path.read_text("utf-8")) if path.exists() else {}


def save_state(path: Path, state: State) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True)
    path.write_text(text + "\n", "utf-8")


def update_sections(state: State, items: list[ET.Element], today: dt.date) -> tuple[int, int]:
    """Look up and remember the section path of every article not seen before.

    Returns the number of first-time lookups and how many of them failed. Retries of
    earlier failures don't count: a few odd articles failing again don't mean that
    derStandard changed its pages.
    """
    lookups = retries = failures = 0
    for item in items:
        aid = article_id(item)
        if aid is None:
            continue
        entry = state.setdefault(aid, {})
        entry["last_seen"] = today.isoformat()
        if "path" in entry or entry.get("attempts", 0) >= MAX_LOOKUP_ATTEMPTS:
            continue
        if lookups or retries:
            time.sleep(PAUSE_SECONDS)
        is_retry = "attempts" in entry
        if is_retry:
            retries += 1
        else:
            lookups += 1
        url = article_url(item)
        try:
            result = parse_article(fetch(url).decode("utf-8", errors="replace"))
        except NETWORK_ERRORS as error:
            log.warning("%s: %r", url, error)
            result = None
        else:
            if result is None:
                log.warning("%s: page names no section path", url)
        if result is None:
            entry["attempts"] = entry.get("attempts", 0) + 1
            if not is_retry:
                failures += 1
        else:
            entry.pop("attempts", None)
            entry.pop("ressort", None)  # stored by earlier versions
            entry["path"], entry["section"] = result
    log.info("Looked up %d new article(s), %d failed; retried %d", lookups, failures, retries)
    return lookups, failures


def forget_old(state: State, today: dt.date, keep: frozenset[str]) -> None:
    """Forget articles that left the source feeds long ago, except those in `keep`:
    the articles still in a published feed, whose section path is needed to move
    them out when another feed takes their section (see taken_elsewhere)."""
    cutoff = (today - dt.timedelta(days=FORGET_AFTER_DAYS)).isoformat()
    for aid in [aid for aid, entry in state.items() if entry["last_seen"] < cutoff]:
        if aid not in keep:
            del state[aid]


# --- feed output -------------------------------------------------------------


def merge_items(
    old: list[ET.Element], current: list[ET.Element], max_items: int
) -> list[ET.Element]:
    """Union of old and current items by article, newest first, capped at max_items.

    For articles in both, the current version wins (it may have been edited).
    """
    merged = {article_id(item): item for item in old}
    merged.update((article_id(item), item) for item in current)
    return sorted(merged.values(), key=published, reverse=True)[:max_items]


def render_feed(feed: Feed, site_url: str, items: list[ET.Element], now: dt.datetime) -> bytes:
    rss = ET.Element("rss", version="2.0")
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = feed.title
    ET.SubElement(channel, "link").text = feed.link
    ET.SubElement(channel, "description").text = feed.description
    ET.SubElement(channel, "language").text = "de-AT"
    ET.SubElement(
        channel,
        f"{{{ATOM_NS}}}link",
        href=f"{site_url}/{feed.slug}.xml",
        rel="self",
        type="application/rss+xml",
    )
    ET.SubElement(channel, "lastBuildDate").text = email.utils.format_datetime(now, usegmt=True)
    channel.extend(copy.deepcopy(item) for item in items)
    ET.indent(rss, space="  ")
    return ET.tostring(rss, encoding="utf-8", xml_declaration=True) + b"\n"


def select_items(
    feed: Feed, feeds: list[Feed], source: list[ET.Element], state: State
) -> list[ET.Element]:
    """The items of `source` that belong in `feed`."""
    entries = [(item, state.get(article_id(item) or "")) for item in source]
    if not feed.other:
        return [
            item
            for item, entry in entries
            if entry and owner(feeds, feed.source, entry.get("path")) is feed
        ]
    return [
        item
        for item, entry in entries
        if entry
        # Wait for pending lookups; articles whose section is still unknown
        # after MAX_LOOKUP_ATTEMPTS land here rather than nowhere.
        and ("path" in entry or entry.get("attempts", 0) >= MAX_LOOKUP_ATTEMPTS)
        and owner(feeds, feed.source, entry.get("path")) is None
    ]


def taken_elsewhere(feed: Feed, feeds: list[Feed], state: State) -> frozenset[str]:
    """The articles with a known section path that another feed takes now, e.g.
    after a feed for a more specific section was added. They leave `feed`, also those
    no longer in the source; the other feed takes them over (see moved_here)."""
    mine = None if feed.other else feed
    return frozenset(
        aid
        for aid, entry in state.items()
        if "path" in entry and owner(feeds, feed.source, entry["path"]) is not mine
    )


def log_uncovered(feed: Feed, matching: list[ET.Element], state: State) -> None:
    """Log the section paths in a catch-all feed's selection, to spot sections that
    deserve a feed of their own."""
    counts = collections.Counter(
        state.get(article_id(item) or "", {}).get("path", "(unknown)") for item in matching
    )
    listed = ", ".join(f"{path} ({count})" for path, count in sorted(counts.items()))
    log.info("%s: section paths: %s", feed.slug, listed or "none")


def last_build(xml: bytes) -> dt.datetime | None:
    try:
        return email.utils.parsedate_to_datetime(
            ET.fromstring(xml).findtext("channel/lastBuildDate")
        )
    except (TypeError, ValueError):
        return None


def published_items(feeds: list[Feed], docs: Path) -> dict[str, list[ET.Element]]:
    """The items in the feed files as they are now, by slug."""
    files = {feed.slug: docs / f"{feed.slug}.xml" for feed in feeds}
    return {
        slug: parse_items(file.read_bytes()) if file.exists() else []
        for slug, file in files.items()
    }


def moved_here(
    feed: Feed, feeds: list[Feed], published: dict[str, list[ET.Element]], state: State
) -> list[ET.Element]:
    """The articles in other feeds of the same source that belong in `feed` now, so
    that a new feed starts with the articles published so far."""
    others = [other for other in feeds if other.source == feed.source and other is not feed]
    items = [item for other in others for item in published[other.slug]]
    return select_items(feed, feeds, items, state)


def update_feed(
    feed: Feed,
    site_url: str,
    matching: list[ET.Element],
    docs: Path,
    moved: Sequence[ET.Element] = (),
    drop: frozenset[str] = frozenset(),
) -> bool:
    """Merge `matching` into docs/<slug>.xml if that changes it. Returns True if written.

    Old items are those in the file, without the articles in `drop`, and those `moved`
    from other feeds. Changes to the feed's settings (title, description, ...) count as
    changes, a different lastBuildDate alone does not.
    """
    path = docs / f"{feed.slug}.xml"
    old_xml = path.read_bytes() if path.exists() else b""
    old = [item for item in parse_items(old_xml) if article_id(item) not in drop] if old_xml else []
    new = merge_items([*moved, *old], matching, feed.max_items)
    built = last_build(old_xml) if old_xml else None
    changed = built is None or render_feed(feed, site_url, new, built) != old_xml
    log.info(
        "%s: %d matching in source, %d from other feeds, %d in feed%s",
        feed.slug,
        len(matching),
        len(moved),
        len(new),
        "" if changed else ", unchanged",
    )
    if changed:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(render_feed(feed, site_url, new, dt.datetime.now(dt.UTC)))
    return changed


# --- landing page and OPML --------------------------------------------------


def feed_url(site_url: str, feed: Feed) -> str:
    return f"{site_url}/{feed.slug}.xml"


def render_row(name: str, link: str, url: str, hint: str = "") -> str:
    """One feed on the landing page: name, copy button, URL and checkbox. Escapes."""
    esc = html.escape
    url = esc(url)
    # Long URLs may wrap after a slash only, not at the hyphens inside a segment.
    scheme, rest = url.split("://", 1)
    shown = f"{scheme}://" + "/<wbr>".join(f"<span>{part}</span>" for part in rest.split("/"))
    hint = f" <small>{esc(hint)}</small>" if hint else ""
    return (
        "    <li>\n"
        '      <span class="name">'
        f'<input type="checkbox" class="pick" value="{url}" '
        f'aria-label="{esc(name)} auswählen" data-js hidden>'
        f'<a href="{esc(link)}">{esc(name)}</a>{hint}</span>\n'
        f'      <button type="button" data-copy="{url}" hidden>Kopieren</button>\n'
        f'      <code><a href="{url}">{shown}</a></code>\n'
        "    </li>"
    )


def render_feed_row(feed: Feed, config: Config) -> str:
    department = config.departments[feed.department].name
    hint = f"alles, was in keinem anderen {department}-Feed landet" if feed.other else ""
    return render_row(feed.name, feed.link, feed_url(config.site_url, feed), hint)


def render_section(anchor: str, heading: str, rows: list[str], before: str, after: str) -> str:
    """A list of feeds with a heading and an "alle auswählen" box. `before` and
    `after` are HTML."""
    items = "\n".join(rows)
    return (
        f'\n  <section class="department" id="{anchor}">\n'
        '  <div class="department-head">\n'
        f"    <h2>{html.escape(heading)}</h2>\n"
        '    <label class="all" data-js hidden>'
        '<input type="checkbox" class="pick-all"> alle auswählen</label>\n'
        f"  </div>{before}\n"
        f'  <ul class="feeds">\n{items}\n  </ul>{after}\n'
        "  </section>\n"
    )


def german_date(day: dt.date) -> str:
    return f"{day.day}. {GERMAN_MONTHS[day.month - 1]} {day.year}"


def render_index(config: Config, template: str, list_changed: dt.date) -> str:
    """The landing page: every feed with its URL, a copy button and a checkbox for the
    OPML selection, grouped by department."""
    esc = html.escape
    groups = config.by_department()
    unsplit = config.unsplit()
    anchors = [(key, config.departments[key].name) for key in groups]
    if unsplit:
        anchors.append((UNSPLIT_ANCHOR, UNSPLIT_HEADING))
    jump = "\n".join(f'    <li><a href="#{key}">{esc(name)}</a></li>' for key, name in anchors)
    alternates = "\n".join(
        f'<link rel="alternate" type="application/rss+xml" title="{esc(feed.title)}" '
        f'href="{esc(feed_url(config.site_url, feed))}">'
        for feed in config.feeds
    )
    sections = []
    # Live blogs and forums have no story ID and go to no feed (see article_id).
    if LIVE in unsplit:
        live = f'<a href="#{UNSPLIT_ANCHOR}">Live-Feed</a>'
    else:
        live = f'<a href="{SITE}/rss/{LIVE}">Live-Feed</a> von derStandard'
    for key, feeds in groups.items():
        rows = [render_feed_row(feed, config) for feed in feeds]
        name = config.departments[key].name
        complete = "".join(
            f'\n  <p class="muted">Zusammen enthalten diese Feeds jeden Artikel des '
            f'<a href="{esc(feed.source)}">offiziellen {esc(name)}-Feeds</a>, außer '
            f"Liveberichten und Foren; die gibt es im {live}.</p>"
            for feed in feeds
            if feed.other
        )
        sections.append(render_section(key, name, rows, "", complete))
    if unsplit:
        departments = [(key, config.departments[key]) for key in unsplit]
        rows = [render_row(d.name, f"{SITE}/{key}", d.source) for key, d in departments]
        before = (
            '\n  <p class="muted">Für diese Ressorts gibt es hier keine Rubrik-Feeds, '
            "sondern die offiziellen Feeds von derStandard.</p>"
        )
        after = (
            '\n  <p class="muted">Einen Feed mit allen Artikeln aller Ressorts bietet '
            f'derStandard unter <a href="{NEWSROOM}">{NEWSROOM.split("://")[1]}</a> an. Er '
            "ist nicht in der OPML-Datei, weil er dieselben Artikel wie alle anderen Feeds "
            "enthält.</p>"
        )
        sections.append(render_section(UNSPLIT_ANCHOR, UNSPLIT_HEADING, rows, before, after))
    return string.Template(template).substitute(
        alternates=alternates,
        jump=jump,
        list_changed=german_date(list_changed),
        departments="".join(sections),
        opml_href=OPML_FILE,
        repo_url=esc(REPO_URL),
    )


def render_opml(config: Config) -> bytes:
    """An OPML 2.0 subscription list with one folder per department, and one with the
    official feeds of the departments without feeds of their own."""
    opml = ET.Element("opml", version="2.0")
    head = ET.SubElement(opml, "head")
    ET.SubElement(head, "title").text = "derStandard-Rubrik-Feeds (inoffiziell)"
    ET.SubElement(head, "ownerId").text = REPO_URL
    body = ET.SubElement(opml, "body")
    for department, feeds in config.by_department().items():
        folder_name = f"derStandard {config.departments[department].name}"
        folder = ET.SubElement(body, "outline", text=folder_name, title=folder_name)
        for feed in feeds:
            ET.SubElement(
                folder,
                "outline",
                type="rss",
                text=feed.title,
                title=feed.title,
                xmlUrl=feed_url(config.site_url, feed),
                htmlUrl=feed.link,
                language="de-AT",
            )
    if unsplit := config.unsplit():
        folder_name = "derStandard (offizielle Feeds)"
        folder = ET.SubElement(body, "outline", text=folder_name, title=folder_name)
        for key in unsplit:
            name = f"derStandard {config.departments[key].name}"
            ET.SubElement(
                folder,
                "outline",
                type="rss",
                text=name,
                title=name,
                xmlUrl=config.departments[key].source,
                htmlUrl=f"{SITE}/{key}",
                language="de-AT",
            )
    ET.indent(opml, space="  ")
    return ET.tostring(opml, encoding="utf-8", xml_declaration=True) + b"\n"


def write_if_changed(path: Path, content: bytes) -> bool:
    """Write `content` to `path` unless it is there already. Returns True if written."""
    if path.exists() and path.read_bytes() == content:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    log.info("%s: written", path.name)
    return True


def update_feed_list(path: Path, config: Config, today: dt.date) -> dt.date:
    """Remember the slugs of all feeds, the departments offered with their official
    feed, and the day either last changed; return that day.

    The landing page shows the day, so readers can tell when feeds were added or
    removed.
    """
    lists = {  # sorted: reordering is no change
        "feeds": sorted(feed.slug for feed in config.feeds),
        "official": sorted(config.unsplit()),
    }
    old = json.loads(path.read_text("utf-8")) if path.exists() else {}
    if all(old.get(key) == value for key, value in lists.items()):
        return dt.date.fromisoformat(old["changed"])
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps({"changed": today.isoformat(), **lists}, indent=1)
    path.write_text(text + "\n", "utf-8")
    log.info("%s: the list of feeds changed", path.name)
    return today


def update_pages(config: Config, docs: Path, template: str, list_changed: dt.date) -> None:
    index = render_index(config, template, list_changed)
    write_if_changed(docs / "index.html", index.encode("utf-8"))
    write_if_changed(docs / OPML_FILE, render_opml(config))


# --- main --------------------------------------------------------------------


def read_source(url: str) -> list[ET.Element] | None:
    """The items of an official feed, or None if it can't be read."""
    log.info("Reading %s", url)
    try:
        return parse_items(fetch(url))
    except (*NETWORK_ERRORS, ET.ParseError, ValueError) as error:
        log.error("%s: %r; its feeds stay as they are", url, error)
        return None


def run(paths: Paths, today: dt.date) -> list[str]:
    """Update everything. Returns the official feeds that could not be read; the
    feeds built from them stay as they are.

    Raises LookupFailedError, before anything is written, if several new articles were
    looked up in all departments together and every lookup failed.
    """
    config = load_config(paths.config)
    feeds = config.feeds
    state = load_state(paths.state)

    sources: dict[str, list[ET.Element]] = {}
    unreadable: list[str] = []
    lookups = failures = 0
    for url in dict.fromkeys(feed.source for feed in feeds):
        items = read_source(url)
        if items is None:
            unreadable.append(url)
            continue
        sources[url] = items
        looked_up, failed = update_sections(state, items, today)
        lookups += looked_up
        failures += failed
    if lookups >= MIN_LOOKUPS_TO_JUDGE and failures == lookups:
        raise LookupFailedError(f"all {lookups} article lookups failed")

    published = published_items(feeds, paths.docs)
    in_feeds = frozenset(article_id(item) or "" for items in published.values() for item in items)
    forget_old(state, today, keep=in_feeds)
    save_state(paths.state, state)
    for feed in feeds:
        if feed.source not in sources:
            continue
        matching = select_items(feed, feeds, sources[feed.source], state)
        if feed.other:
            log_uncovered(feed, matching, state)
        moved = moved_here(feed, feeds, published, state)
        drop = taken_elsewhere(feed, feeds, state)
        update_feed(feed, config.site_url, matching, paths.docs, moved, drop)
    list_changed = update_feed_list(paths.feed_list, config, today)
    update_pages(config, paths.docs, INDEX_TEMPLATE.read_text("utf-8"), list_changed)
    return unreadable


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        unreadable = run(Paths.under(Path(__file__).resolve().parent), dt.date.today())
    except LookupFailedError as error:
        log.error("%s; nothing saved. Has derStandard changed its pages?", error)
        return EXIT_NOTHING_SAVED
    if unreadable:
        log.error("Not updated, official feed unreadable: %s", ", ".join(unreadable))
        return EXIT_DEPARTMENTS_SKIPPED
    return 0


if __name__ == "__main__":
    sys.exit(main())
