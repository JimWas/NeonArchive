# NEON ARCHIVE

A Python desktop website scraper that builds browsable offline copies of linked pages and supporting files. The GUI combines animated Matrix rain, cyberpunk colors, mission telemetry, and the included Nasalization font.

## Quick start

Use Python 3.10 or newer and a desktop environment supported by the installed Qt version. Development verification so far has been on macOS with Python 3.13; other platforms need their own verification.

From the project folder:

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python app.py
```

On Windows, use `py -m venv .venv` and activate with `.venv\Scripts\activate.bat` in Command Prompt or `.venv\Scripts\Activate.ps1` in PowerShell.

On macOS, double-click **Launch.command**. It changes to the project folder, creates `.venv` if needed, installs dependencies if their imports fail, and starts the app. Python 3 must already be installed. If the launcher is not executable, run `chmod +x Launch.command` from this folder.

## Build a macOS .app

The same GUI can be packaged as a self-contained `Neon Archive.app` (no Python installation required on the target Mac):

```sh
./build_macos_app.sh
open "dist/Neon Archive.app"
```

The script installs PyInstaller into `.venv`, bundles PySide6, `scraper.py`, `vbulletin.py`, and `Nasalization.otf`, applies an ad-hoc signature, and writes `dist/Neon-Archive-macOS-<arch>.zip` and `.dmg` (the DMG includes an Applications shortcut). The bundle is **arm64** when built on Apple Silicon and **x86_64** when built on an Intel Mac; build on the architecture you intend to distribute. It is not notarized, so a copy downloaded from the internet may need **System Settings → Privacy & Security → Open Anyway** or `xattr -dr com.apple.quarantine "/Applications/Neon Archive.app"`. For wider distribution, sign with an Apple Developer ID and notarize.

The app stores archives and cookies outside the bundle (default destination `~/Downloads/Neon Archives`), so replacing the app does not affect saved archives.

## Archive a website

1. Enter the website's final canonical URL, such as `https://example.com/`. The GUI adds `https://` if no scheme is supplied.
2. Choose an archive destination. The default is `~/Downloads/Neon Archives`.
3. Set a page limit and delay. Defaults are **500 page-link requests** and **0.25 seconds** between request starts.
4. Choose whether to respect `robots.txt` and include external supporting files. Both default to enabled.
5. Select **Initiate Archive** and watch the counters and activity log.
6. Select **Open Offline Site** when the entry page has been saved.

Each GUI run creates a separate `<hostname>-<timestamp>` folder. **Abort** requests cancellation and allows final link repair to finish. Closing during a run requests cancellation; close the window again after finalization.

## Archive a vBulletin forum

Forum mode is for authenticated vBulletin 4 boards. It discovers the visible forum tree, every thread, and every page of every thread, then writes one consolidated offline page per thread with posts, quotes, signatures, polls, attachments, and external post images.

1. Log in to the forum in your browser.
2. Export the site's cookies while still logged in. The cookie file can be the JSON array produced by common browser cookie-export extensions, a Playwright `storage_state.json`, a Netscape `cookies.txt`, or a simple `{"name": "value"}` JSON object. The verified BB-8 example is `~/Downloads/BB8Builders.json`.
3. In the GUI, enter the forum base URL (for example `https://bb8builders.club/forum/`), tick **vBulletin forum archive**, choose the cookie file, and choose a destination.
4. Leave **Thread limit** at `0` to archive every thread, or set a smaller number for a trial run. **Request delay** defaults to `0.25` seconds.
5. Select **Initiate Forum Archive**. Forum mode uses a stable `<destination>/<host>-forum-archive` folder, so stopping and starting again resumes completed threads and skips existing attachments.

The headless equivalent is:

```sh
.venv/bin/python vbulletin.py \
  --url "https://bb8builders.club/forum/" \
  --cookies "$HOME/Downloads/BB8Builders.json" \
  --output "$HOME/Downloads/BB8Builders-Forum-Archive" \
  --delay 0.25
```

Useful options: `--limit N` (archive only N threads), `--forums 9,10` (the exact forum IDs to discover; run `--list-forums` to print them), `--no-images` (do not download external post images), `--no-attachments`, `--raw` (also keep each original thread page), `--max-total-gb 10`, and `--no-resume`. On macOS, **Archive BB8 Forum.command** runs the command above with the same defaults.

Forum archive layout:

```text
<archive-folder>/
  index.html                 forum tree and archive summary
  all-threads.html           searchable list of every archived thread
  forums/                    one index page per forum
  threads/<forum-id>/        one HTML page plus one JSON file per thread
  attachments/               original files, named by attachment ID
  media/                     external images used inside posts
  state/                     resumable thread, attachment, and error logs
  manifest.json              final counters and error summary
  README.txt                 archive-specific notes
```

Thread pages are self-contained: scripts and event handlers are removed, vBulletin session/token query parameters are stripped, local thread and forum links are rewritten, and external images and attachments are stored locally. Per-thread JSON keeps the parsed post metadata and rewritten post HTML for later processing.

The archiver only sees forums and threads your account can see. It does not download private messages, member profiles, the wiki, the separate Files section, or pages that require a POST action. If a thread page or attachment fails, the error is recorded in `state/errors.jsonl`, the manifest, and the activity log; the rest of the archive continues. Dead or extremely slow external image hosts are retried a few times and then skipped for the remainder of the run, leaving those images linked online. A disk/size guard stops binary downloads before the destination volume is full while continuing to save text. Cookies are scoped to the forum host and are never sent to external image hosts or written into the archive.

## What is downloaded

- Linked pages on the same exact host, including query-string variants.
- Referenced stylesheets, scripts, images, fonts, icons, frames, and media sources.
- Resources referenced by CSS imports and `url()` declarations.
- Optional external supporting files, including CDN resources. External HTML is not saved.
- In forum mode: every visible forum, thread, and thread page; post text and formatting; quotes; signatures; polls; attachments; and external images embedded in posts.

The mirror archive contains `index.html` as its entry point, hashed files under `files/`, and `manifest.json` with original URLs, saved paths, counters, and per-URL errors. The forum archive uses the layout described above. HTML and CSS are rewritten for offline browsing; they are not byte-for-byte source backups.

## Scope and limitations

Only the exact hostname and port are considered the same host. Subdomains, `www` aliases, and explicit versus implicit ports are distinct. HTTP and HTTPS URLs on the same host are allowed. Page redirects to another host are rejected: start from the final canonical URL.

The mirror mode downloads public client-side files only. Forum mode adds cookie authentication for the forum host. Neither mode can recover server-side source code, databases, or unpublished files. Neither executes JavaScript, submits forms, discovers unlinked pages, or reads sitemaps. JavaScript imports, API-driven content, streaming playlists, and complex `srcset` syntax are not fully mirrored. Unavailable links can still point online.

The page limit bounds URLs scheduled through page links, not all responses, total assets, memory, or disk use. Each response has a default 50 MiB limit. Downloaded HTML found through a supporting-file reference can also discover links; see the developer guide for details.

Mirror mode respects `robots.txt` by default. Missing robots files (HTTP 404/410) are accepted; other robots-check failures stop the run. Forum mode does not check `robots.txt` because it works inside an authenticated member session; use it only with the site owner's permission or for your own personal archive. Only archive sites you have permission to copy.

## Browse through a local server

If browser restrictions prevent scripts from working with `file://`, serve the archive locally:

```sh
python3 -m http.server 8000 --bind 127.0.0.1 --directory "/path/to/archive-folder"
```

Open `http://127.0.0.1:8000` in your browser. Stop the server with Ctrl+C. This does not restore a site's backend or remote APIs.

## Development

The core crawler can be imported without Qt. The desktop app uses PySide6 Essentials, Requests handles HTTP, and Beautiful Soup parses HTML. Dependency ranges are listed in `requirements.txt`; no lockfile or packaged executable is provided.

Run the automated local-fixture tests:

```sh
python -m unittest discover -s tests -v
```

The mirror tests create a temporary server bound to `127.0.0.1`; the forum tests use fixture HTML and a fake HTTP layer, so they need no login or network. The environment must allow local socket binding for the mirror tests.

- [Developer documentation](documentation.md): architecture, API, archive format, extension points, and troubleshooting.
- [Changelog](changelog.md): initial implementation and subsequent documentation work.

## Distribution

No project license or font license file is currently included. Confirm the intended software license and the Nasalization font's redistribution terms before distributing a release.
