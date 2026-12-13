# Changelog

This log records changes present in this project. Dates describe local development work, not published releases. There is no formal release/tag process yet; the HTTP user-agent's `1.0` identifier is not a package release version.

## Unreleased

### macOS .app packaging — 2026-12-13

#### Added

- `build_macos_app.sh` and `requirements-build.txt` to produce a self-contained, ad-hoc-signed `Neon Archive.app` and zip for the build architecture.
- `resource_path()` so `Nasalization.otf` loads from either a source checkout or a PyInstaller bundle.
- README and developer notes for building, running, and distributing the app.

### vBulletin forum archiver — 2026-12-13

#### Added

- `vbulletin.py`: authenticated vBulletin 4 crawler with forum/thread discovery, multi-page thread parsing, post/author/date/quote/signature/poll capture, attachment downloads, external post-image caching, and structured per-thread JSON.
- Cookie-file support for browser JSON exports, Playwright storage state, Netscape cookies, and simple name/value JSON. Cookies are domain-scoped so they are never sent to external image hosts.
- Self-contained offline thread pages plus forum, all-thread, and root indexes with client-side filtering; sanitized HTML and local link repair.
- Resumable JSONL state, retry/backoff, manual redirect handling, vBulletin charset detection, disk/size guards, and session-expiry detection.
- CLI (`python vbulletin.py`) with forum listing, per-forum filters, thread limits, raw-page retention, and headless operation.
- **Archive BB8 Forum.command** macOS launcher for the BB-8 Builders Club forum.
- GUI forum mode with cookies picker, stable resumable destination, thread limit, and forum-specific telemetry.
- Fixture tests for cookies, parsers, full archive rendering, and resume.

#### Changed

- GUI window is taller to fit the forum controls; counters now show pages/threads, posts, files, bytes, and errors.
- README and developer documentation cover forum mode, output layout, security, resume, and troubleshooting.

### Documentation — 2026-10-21

- Expanded `README.md` with setup, usage, crawl scope, limitations, testing, and distribution notes.
- Added `documentation.md` for developer onboarding, crawler internals, Qt threading, configuration, callbacks, output format, testing, and extension guidance.
- Added this changelog to establish a maintained history.
- No application behavior changes in this documentation update.

## Initial implementation — 2026-10-19

### Added

- Python website crawler with a FIFO queue, URL deduplication, same-host page discovery, and optional external supporting files.
- HTML asset discovery, basic image source-set handling, CSS imports, and CSS URL discovery.
- Offline HTML/CSS link rewriting, URL-hashed filenames, extension inference for extensionless resources, and a generated archive entry page.
- JSON manifests with URL-to-file mappings, transfer counters, cancellation status, and per-URL errors.
- Configurable page-link limit, request delay, robots.txt enforcement, and a per-response size limit.
- Explicit redirect handling, connection/read timeouts, and cooperative cancellation with partial-archive finalization.
- PySide6 desktop GUI with background crawling, telemetry, activity logs, destination selection, and an offline-site button.
- Animated Matrix backdrop and mission-control styling using the supplied Nasalization font.
- macOS launcher, virtual-environment setup instructions, and minimal Qt Essentials dependencies.
- Four local-fixture tests covering crawling and rewriting, page limits, pre-cancelled runs, and safe/query-specific paths. The crawl fixture also covers robots exclusions, redirects, nested CSS resources, UTF-8 HTML, and extensionless images.

## Maintaining this file

Add new entries under **Unreleased**, grouped by Added, Changed, Fixed, or Removed as appropriate. Describe observable behavior and compatibility changes. When formal releases begin, move the relevant entries into a dated version section matching the actual release tag. Do not describe planned features as completed work.
