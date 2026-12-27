# Changelog

Versions follow [Semantic Versioning](https://semver.org). What counts as the public
interface are the feed URLs: removing or renaming one is a major version, new feeds
and features are a minor one, fixes a patch. The automatic feed updates have no
version.

## [1.2.0] - 2026-12-27

### Changed

- A new feed starts with the matching articles that other feeds of the department have
  published so far, not only with those still in the official feed.

## [1.1.1] - 2026-12-27

### Fixed

- Recht › Blogs also takes Mit Recht gegen Gewalt, Rechtsblog: Pichler Rechtsanwalt,
  Steuerblog voraus and Zivilrechtsblog, which were in Recht › Sonstiges.

## [1.1.0] - 2026-12-27

### Added

- Feeds for the sections of 13 more departments, from International to Recht, each with
  a catch-all feed.
- Wissenschaft feeds for Blogs, Forschung Spezial, Materie and Welt.
- German [landing page](https://chris-lep.github.io/derstandard-feeds/) with all feeds
  and an OPML file, for all feeds or a selection. It also lists the official feeds of
  the departments that are not split.

### Changed

- Articles are matched by the section path in the article page instead of the section
  name. Within a department, each article is in one feed only.
- The feeds are updated up to four times a day instead of twice.

### Fixed

- An official feed that can't be read no longer stops the update of all departments,
  and neither do a few articles without a section path.
- Dropped and incomplete connections are retried.
- A new feed takes its articles out of the catch-all feed even if they left the
  official feed more than 30 days ago.

## 1.0.0 - 2026-11-28

- Feeds for the sections of derStandard Wissenschaft.

[1.2.0]: https://github.com/chris-lep/derstandard-feeds/releases/tag/v1.2.0
[1.1.1]: https://github.com/chris-lep/derstandard-feeds/releases/tag/v1.1.1
[1.1.0]: https://github.com/chris-lep/derstandard-feeds/releases/tag/v1.1.0
