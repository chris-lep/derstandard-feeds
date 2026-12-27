# derstandard-feeds

**Feeds abonnieren: [chris-lep.github.io/derstandard-feeds](https://chris-lep.github.io/derstandard-feeds/)**

Unofficial RSS feeds for individual sections of [derStandard.at](https://www.derstandard.at)
that have no feed of their own. Not affiliated with derStandard.

The [landing page](https://chris-lep.github.io/derstandard-feeds/) lists every feed and
offers them as an OPML file to import into a feed reader, all at once or a selection.

A GitHub Actions workflow updates the feeds up to four times a day. It is scheduled
for 00:07, 06:07, 12:07 and 18:07 Vienna time, but GitHub often starts it several
hours late and sometimes skips a run.

## How it works

derStandard publishes official RSS feeds per department (e.g.
[Wissenschaft](https://www.derstandard.at/rss/wissenschaft)), but not per section.
Every article page names its section path in a meta tag:

```html
<meta name="cXenseParse:taxonomy" content="wissenschaft/zeit/archaeologie" />
```

[`build_feeds.py`](build_feeds.py) therefore

1. reads the official feed of each department,
2. requests each article page once to read its section path, and remembers it in
   [`state/sections.json`](state/sections.json),
3. copies the items of each feed's sections (and the sections below them)
   unchanged into `docs/<slug>.xml`, keeping the newest 50. Within a
   department, each article goes to one feed only: the one with the most
   specific path, so Archäologie (`wissenschaft/zeit/archaeologie`) is not also
   in Zeit. An article that derStandard lists in the official feeds of several
   departments is in one feed of each. Each department's catch-all feed
   (`other = true`) gets every article its other feeds don't take. Live blogs and forums (`/jetzt/livebericht/...`) go to no feed: their
   title changes with every update. The landing page points to the official
   Live feed instead,
4. writes the landing page `docs/index.html` (from
   [`templates/index.html`](templates/index.html)) and the OPML file
   `docs/derstandard-feeds.opml`. They change only when `feeds.toml` or the
   template does. The page shows the day the list of feeds last changed, kept in
   [`state/feed-list.json`](state/feed-list.json).

Not every department is split: Wirtschaft and Karriere articles hardly ever name
a section below the department, and Podcast and Live have no sections worth
splitting. The landing page and the OPML file list their official feeds instead.
Newsroom (all departments) is only linked, and Video's official feed returns 404.

GitHub Pages serves `docs/`. Only new articles are requested, one per second,
with a user agent that identifies this project. The workflow commits only when
something changed.

The official feeds hold a limited number of articles, at least the last day and a
half or so in the busiest departments (Panorama, Sport) and much more in others. A
few missed runs therefore lose nothing, but two days without a run could.

If an official feed can't be read, the feeds of that department stay as they are, the
others are updated, and the workflow run is marked as failed.

## Adding a feed

Add a `[[feed]]` block with `slug`, `name` and `path` to
[`feeds.toml`](feeds.toml); a feed of a new department also needs an entry in
`[departments]`. `state/sections.json` lists the section path of every recent
article, and each run logs the paths that ended up in the catch-all feeds, so
sections that deserve a feed of their own show up in the workflow log. From then
on, articles of that section go to the new feed instead of the catch-all feed,
which also drops those it already has. The new feed starts with
the matching articles still in the official feed, which covers the last few
days. The landing page and the OPML file pick up the new feed on the next run.

Slugs are public URLs: changing one breaks existing subscriptions.

## Development

Requires Python 3.11+ and no third-party packages. Development tools come from
a conda environment:

```sh
conda env create -f environment.yml
conda activate derstandard-feeds

python -m unittest   # tests (no network access)
ruff check .         # lint
ruff format .        # format
python build_feeds.py  # live run: updates docs/ and state/
```

## Releases

[`CHANGELOG.md`](CHANGELOG.md) lists the versions and says what counts as major, minor
and patch. For a new version, add it there, set it in `pyproject.toml` and as `VERSION`
in `build_feeds.py` (a test checks that all three agree), commit, and tag the commit:

```sh
git tag -a v1.2.3 -m "v1.2.3"
git push --follow-tags
```

## Notes

- Feed items (titles, teasers, image links) are copied from derStandard's own
  public RSS feed; their content belongs to derStandard. The [MIT license](LICENSE)
  covers only the code in this repository.
- If derStandard changes its pages so that section paths can no longer be read, the
  feeds stop updating until the script is adapted. They don't fill up with
  wrongly sorted articles in the meantime.
