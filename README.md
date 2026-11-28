# derstandard-feeds

Unofficial RSS feeds for individual sections of [derStandard.at](https://www.derstandard.at)
that have no feed of their own. Not affiliated with derStandard.

Feed URLs: `https://chris-lep.github.io/derstandard-feeds/` followed by

| Section of [Wissenschaft](https://www.derstandard.at/wissenschaft) | Feed |
| --- | --- |
| [Archäologie](https://www.derstandard.at/wissenschaft/zeit/archaeologie) | [`wissenschaft/archaeologie.xml`](https://chris-lep.github.io/derstandard-feeds/wissenschaft/archaeologie.xml) |
| [Klima](https://www.derstandard.at/wissenschaft/klima) | [`wissenschaft/klima.xml`](https://chris-lep.github.io/derstandard-feeds/wissenschaft/klima.xml) |
| [Künstliche Intelligenz](https://www.derstandard.at/wissenschaft/kuenstlicheintelligenz) | [`wissenschaft/kuenstliche-intelligenz.xml`](https://chris-lep.github.io/derstandard-feeds/wissenschaft/kuenstliche-intelligenz.xml) |
| [Mensch](https://www.derstandard.at/wissenschaft/mensch) | [`wissenschaft/mensch.xml`](https://chris-lep.github.io/derstandard-feeds/wissenschaft/mensch.xml) |
| [Natur](https://www.derstandard.at/wissenschaft/natur) | [`wissenschaft/natur.xml`](https://chris-lep.github.io/derstandard-feeds/wissenschaft/natur.xml) |
| [Technik](https://www.derstandard.at/wissenschaft/technik) | [`wissenschaft/technik.xml`](https://chris-lep.github.io/derstandard-feeds/wissenschaft/technik.xml) |
| [Weltraum](https://www.derstandard.at/wissenschaft/weltraum) | [`wissenschaft/weltraum.xml`](https://chris-lep.github.io/derstandard-feeds/wissenschaft/weltraum.xml) |
| [Zeit](https://www.derstandard.at/wissenschaft/zeit) | [`wissenschaft/zeit.xml`](https://chris-lep.github.io/derstandard-feeds/wissenschaft/zeit.xml) |
| Everything else (blogs, series, other sections) | [`wissenschaft/sonstiges.xml`](https://chris-lep.github.io/derstandard-feeds/wissenschaft/sonstiges.xml) |

Subscribed together, the nine feeds contain every article of the official
Wissenschaft feed. Updated twice a day (06:07 and 18:07 Vienna time) by a
GitHub Actions workflow.

## How it works

derStandard publishes official RSS feeds per department (e.g.
[Wissenschaft](https://www.derstandard.at/rss/wissenschaft)), but not per section.
Every article page names its section in its `<title>`:

```
Ein KI-Ergebnis erschüttert eine alte Annahme der Informatik - Künstliche Intelligenz - derStandard.at › Wissenschaft
```

[`build_feeds.py`](build_feeds.py) therefore

1. reads the official department feed,
2. requests each article page once to read its section, and remembers it in
   [`state/sections.json`](state/sections.json),
3. copies the items of each wanted section unchanged into `docs/<slug>.xml`,
   keeping the newest `max_items`; a catch-all feed (`other = true`) gets
   every article no section feed covers.

GitHub Pages serves `docs/`. Only new articles are requested, one per second,
with a user agent that identifies this project. The workflow commits only when
something changed.

An article in the official feed stays there for a few days, so a missed run
(GitHub's scheduler occasionally skips or delays runs) loses nothing.

## Adding a feed

Add a `[[feed]]` block to [`feeds.toml`](feeds.toml). The `section` must match
the section name in the article titles exactly; `state/sections.json` lists all
sections seen so far. From then on, articles of that section go to the new
feed instead of the catch-all feed (articles already in the catch-all feed stay
there). The new feed starts with the matching articles still in the official
feed, which covers the last few days.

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

## Notes

- Feed items (titles, teasers, image links) are copied from derStandard's own
  public RSS feed; their content belongs to derStandard. The [MIT license](LICENSE)
  covers only the code in this repository.
- If derStandard changes its pages so that sections can no longer be read, the
  feeds stop updating until the script is adapted. They don't fill up with
  wrongly sorted articles in the meantime.
