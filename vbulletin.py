"""Authenticated vBulletin 4 forum archiver.

The archiver logs in with exported browser cookies, discovers the visible forum
tree, walks every thread page, and writes a self-contained offline archive:
consolidated thread pages, per-thread JSON, attachments, external post images,
forum/thread indexes, and a manifest.  It is deliberately independent of Qt so
it can also run from the command line.

Designed against vBulletin 4.2.x (bb8builders.club).  vBulletin 3 and 5 use
different markup; the parsers below fall back where practical but are not
guaranteed to work with those versions.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import math
import mimetypes
import os
import re
import shutil
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import Message
from http.cookiejar import Cookie
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup

DEFAULT_USER_AGENT = (
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36'
)
PAGE_BODY_LIMIT = 24 * 1024 * 1024
STATE_VERSION = 1


class ArchiveError(RuntimeError):
    """A fatal archive problem."""


class LoginError(ArchiveError):
    """The supplied cookies do not represent a logged-in session."""


class FetchError(ArchiveError):
    """An HTTP request could not be completed."""

    def __init__(self, message, status=None, url=None):
        super().__init__(message)
        self.status = status
        self.url = url


class Cancelled(ArchiveError):
    """The caller requested cancellation."""


@dataclass
class ForumOptions:
    url: str
    output: Path
    cookies: Path | None = None
    delay: float = 0.25
    timeout: float = 30.0
    retries: int = 4
    thread_limit: int = 0
    forum_ids: tuple[int, ...] = ()
    include_attachments: bool = True
    download_images: bool = True
    external_images: bool = True
    max_attachment_mb: int = 100
    max_media_mb: int = 30
    max_total_gb: float = 0.0
    reserve_gb: float = 1.0
    keep_raw: bool = False
    resume: bool = True
    user_agent: str = DEFAULT_USER_AGENT


@dataclass
class Resource:
    url: str
    final_url: str
    status: int
    headers: dict
    body: bytes
    content_type: str


@dataclass
class Attachment:
    id: int
    url: str
    filename: str = ''
    path: Path | None = None
    size: int = 0
    content_type: str = ''
    sha256: str = ''
    error: str = ''

# ---------------------------------------------------------------------------
# Small helpers


def text_of(node):
    if node is None:
        return ''
    return ' '.join(node.get_text(' ', strip=True).split())


def decode_html(data, content_type=''):
    """vBulletin 4 often declares ISO-8859-1 while emitting Windows-1252."""
    match = re.search(r'charset\s*=\s*["\']?([\w.-]+)', content_type or '', re.I)
    charset = match.group(1).lower() if match else ''
    if charset in {'iso-8859-1', 'latin-1', 'latin1', 'windows-1252', 'cp1252'}:
        return data.decode('cp1252', 'replace')
    if charset and charset not in {'utf-8', 'utf8'}:
        try:
            return data.decode(charset, 'replace')
        except LookupError:
            pass
    try:
        return data.decode('utf-8')
    except UnicodeDecodeError:
        return data.decode('cp1252', 'replace')


def safe_slug(value, max_length=70):
    value = unicodedata.normalize('NFKD', value or '')
    value = value.encode('ascii', 'ignore').decode('ascii')
    value = re.sub(r'[^A-Za-z0-9]+', '-', value).strip('-').lower()
    return value[:max_length].strip('-') or 'item'


def safe_filename(value, fallback='file', max_length=120):
    value = (value or '').replace('\\', '/').split('/')[-1]
    value = unicodedata.normalize('NFKD', value)
    value = value.encode('ascii', 'ignore').decode('ascii')
    value = re.sub(r'[^A-Za-z0-9._-]+', '_', value).strip('._-')
    value = value[:max_length].strip('._-')
    return value or fallback


def human_size(num):
    num = float(num or 0)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if num < 1024 or unit == 'TB':
            return f'{num:.0f} {unit}' if unit == 'B' else f'{num:.1f} {unit}'
        num /= 1024


def scrub_url(url):
    """Remove vBulletin session/token parameters from links before archiving."""
    try:
        parts = urlsplit(url)
        if not parts.query:
            return url
        blocked = {'s', 'securitytoken', 'logouthash', 'logout_hash'}
        query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
                 if key.lower() not in blocked]
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
    except ValueError:
        return url


def extract_forum_id(url):
    match = re.search(r'forumdisplay\.php\?(?:(\d+)|f=(\d+))', url or '')
    if match:
        return int(match.group(1) or match.group(2))
    match = re.search(r'[?&]f=(\d+)', url or '')
    return int(match.group(1)) if match else None


def extract_thread_id(url):
    match = re.search(r'showthread\.php\?(?:(\d+)|t=(\d+))', url or '')
    if match:
        return int(match.group(1) or match.group(2))
    match = re.search(r'[?&]t=(\d+)', url or '')
    return int(match.group(1)) if match else None


def extract_attachment_id(url):
    match = re.search(r'attachment\.php\?[^#]*?attachmentid=(\d+)', url or '', re.I)
    return int(match.group(1)) if match else None


def parse_disposition_filename(headers, fallback=''):
    value = headers.get('content-disposition') or headers.get('Content-Disposition') or ''
    if value:
        message = Message()
        message['content-disposition'] = value
        filename = message.get_filename()
        if filename:
            filename = unquote(filename)
            try:
                filename = filename.encode('latin-1').decode('utf-8')
            except (UnicodeEncodeError, UnicodeDecodeError):
                pass
            return filename
    return fallback


def load_cookie_jar(path, host):
    """Load a Chrome/Firefox JSON export, Playwright state, or Netscape file.

    Only cookies that belong to *host* are installed, so the session cookies
    can never be sent to external image hosts.
    """
    if not path:
        return requests.cookies.RequestsCookieJar(), 0
    path = Path(path).expanduser()
    if not path.exists():
        raise LoginError(f'Cookie file not found: {path}')
    raw = path.read_text(encoding='utf-8', errors='replace').strip()
    cookies = []
    if raw.startswith('[') or raw.startswith('{'):
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise LoginError(f'Cookie file is not valid JSON: {exc}') from exc
        if isinstance(data, dict) and isinstance(data.get('cookies'), list):
            cookies = data['cookies']
        elif isinstance(data, list):
            cookies = data
        elif isinstance(data, dict):
            cookies = [{'name': name, 'value': value, 'domain': host, 'path': '/'}
                       for name, value in data.items()]
        else:
            raise LoginError('Unrecognised cookie JSON structure.')
    else:
        for line in raw.splitlines():
            if not line.strip() or line.startswith('#'):
                continue
            parts = line.split('\t')
            if len(parts) >= 7:
                domain, _flag, cookie_path, secure, expires, name, value = parts[:7]
                cookies.append({
                    'domain': domain, 'path': cookie_path, 'secure': secure.upper() == 'TRUE',
                    'expirationDate': float(expires) if expires.isdigit() else None,
                    'name': name, 'value': value,
                })

    jar = requests.cookies.RequestsCookieJar()
    host = host.lower()
    count = 0
    now = time.time()
    for item in cookies:
        if not isinstance(item, dict) or not item.get('name'):
            continue
        domain = str(item.get('domain') or host).lower()
        bare = domain.lstrip('.')
        if bare != host and not (domain.startswith('.') and host.endswith('.' + bare)):
            continue
        expires = item.get('expirationDate')
        try:
            expires = int(float(expires)) if expires else None
        except (TypeError, ValueError):
            expires = None
        if expires and expires < now:
            # Keep expired cookies out of the jar; the export is stale.
            continue
        name = str(item['name'])
        value = str(item.get('value') or '')
        cookie_path = str(item.get('path') or '/')
        rest = {}
        if item.get('httpOnly'):
            rest['HttpOnly'] = None
        try:
            jar.set_cookie(Cookie(
                version=0,
                name=name,
                value=value,
                port=None,
                port_specified=False,
                domain=domain,
                domain_specified=domain.startswith('.'),
                domain_initial_dot=domain.startswith('.'),
                path=cookie_path,
                path_specified=True,
                secure=bool(item.get('secure')),
                expires=expires,
                discard=expires is None,
                comment=None,
                comment_url=None,
                rest=rest,
                rfc2109=False,
            ))
        except (ValueError, TypeError) as exc:
            raise LoginError(f'Could not load cookie {name!r}: {exc}') from exc
        count += 1
    return jar, count


class Fetcher:
    """Polite single-session HTTP client with retries and manual redirects."""

    def __init__(self, options: ForumOptions, event, cancel):
        self.options = options
        self.event = event or (lambda *_: None)
        self.cancel = cancel or threading.Event()
        self.host = urlsplit(options.url).hostname or ''
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': options.user_agent,
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9',
            'Accept-Encoding': 'gzip, deflate',
        })
        self.session.max_redirects = 10
        # requests still parses Location on allow_redirects=False; tolerate
        # non-ASCII bytes in vBulletin's SEO redirects.
        self.session.get_redirect_target = self._tolerant_location
        self.last_request = 0.0
        self.bytes = 0
        self.requests = 0
        self.cookies_loaded = 0

    @staticmethod
    def _decode_location(location):
        if location:
            try:
                location = location.encode('latin-1').decode('utf-8')
            except (UnicodeEncodeError, UnicodeDecodeError):
                pass
        return location

    @classmethod
    def _tolerant_location(cls, response):
        return cls._decode_location(response.headers.get('location'))

    def load_cookies(self, path):
        jar, count = load_cookie_jar(path, self.host)
        self.session.cookies = jar
        self.cookies_loaded = count
        return count

    def close(self):
        self.session.close()

    def _wait(self):
        wait = self.options.delay - (time.monotonic() - self.last_request)
        if wait > 0 and self.cancel.wait(wait):
            raise Cancelled('Cancelled')
        if self.cancel.is_set():
            raise Cancelled('Cancelled')

    def _request(self, url, headers, limit, deadline=None, retries=None, timeout=None):
        last_error = None
        attempts = max(1, self.options.retries if retries is None else retries)
        for attempt in range(attempts):
            self._wait()
            self.last_request = time.monotonic()
            self.requests += 1
            try:
                response = self.session.get(
                    url, timeout=timeout or (15, self.options.timeout), stream=True,
                    allow_redirects=False, headers=headers,
                )
            except requests.RequestException as exc:
                last_error = FetchError(f'{type(exc).__name__}: {exc}', url=url)
                self._backoff(attempt)
                continue

            with response:
                status = response.status_code
                if status in (429, 500, 502, 503, 504):
                    last_error = FetchError(f'HTTP {status}', status=status, url=url)
                    retry_after = response.headers.get('Retry-After', '')
                    delay = 5 if status == 429 else 2
                    try:
                        delay = max(delay, float(retry_after))
                    except ValueError:
                        pass
                    self._backoff(attempt, minimum=delay)
                    continue
                if status >= 400:
                    raise FetchError(f'HTTP {status}', status=status, url=url)

                length = response.headers.get('Content-Length', '')
                try:
                    if length and int(length) > limit:
                        raise FetchError(f'Response exceeds {human_size(limit)} limit', url=url)
                except ValueError:
                    pass

                chunks = []
                size = 0
                started = time.monotonic()
                for chunk in response.iter_content(65536):
                    if self.cancel.is_set():
                        raise Cancelled('Cancelled')
                    if deadline and time.monotonic() - started > deadline:
                        raise FetchError(f'Response exceeded the {deadline:.0f}s download deadline', url=url)
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > limit:
                        raise FetchError(f'Response exceeds {human_size(limit)} limit', url=url)
                    chunks.append(chunk)
                body = b''.join(chunks)
                self.bytes += len(body)
                return Resource(
                    url=url,
                    final_url=url,
                    status=status,
                    headers=response.headers,
                    body=body,
                    content_type=(response.headers.get('Content-Type') or '').split(';')[0].strip().lower(),
                )
        raise last_error or FetchError('Request failed', url=url)

    def _backoff(self, attempt, minimum=0):
        delay = min(30, max(minimum, 0.8 * (2 ** attempt)))
        if self.cancel.wait(delay):
            raise Cancelled('Cancelled')

    def get(self, url, *, limit=PAGE_BODY_LIMIT, kind='page', referer=None, same_host=True,
            deadline=120, retries=None, timeout=None):
        headers = {}
        if referer:
            headers['Referer'] = referer
        current = url
        for _ in range(11):
            response = self._request(current, headers, limit, deadline, retries, timeout)
            if 300 <= response.status < 400:
                location = self._decode_location(response.headers.get('location'))
                if not location:
                    raise FetchError(f'HTTP {response.status} without Location', status=response.status, url=current)
                target = urljoin(current, location)
                if same_host and (urlsplit(target).hostname or '').lower() != self.host.lower():
                    raise FetchError('Redirect leaves the forum host', url=current)
                current = target
                continue
            response.final_url = current
            return response
        raise FetchError('Too many redirects', url=url)


# ---------------------------------------------------------------------------
# Archive


class ForumArchive:
    def __init__(self, options: ForumOptions, event=None, cancel=None):
        self.options = options
        self.event = event or (lambda *_: None)
        self.cancel = cancel or threading.Event()
        self.start_url = self.normalize_start(options.url)
        self.root = Path(options.output).expanduser().resolve()
        self.base_url = self.start_url
        self.root_url = urljoin(self.base_url, 'forum.php')
        self.host = urlsplit(self.base_url).hostname or ''
        self.site_title = 'vBulletin archive'
        self.forums = {}
        self.threads = {}
        self.thread_paths = {}
        self.forum_paths = {}
        self.archived = {}
        self.attachments = {}
        self.media = {}
        self.errors = []
        self.error_count = 0
        self.media_errors = 0
        self.posts_count = 0
        self.attachment_count = 0
        self.media_count = 0
        self.media_failed_hosts = {}
        self.loaded_bytes = 0
        self.binary_disabled = False
        self.fetcher = None
        self.ordered_threads = []
        self._state_appends = {}

        self.threads_dir = self.root / 'threads'
        self.forums_dir = self.root / 'forums'
        self.attachments_dir = self.root / 'attachments'
        self.media_dir = self.root / 'media'
        self.state_dir = self.root / 'state'
        self.raw_dir = self.root / 'raw'

    @staticmethod
    def normalize_start(url):
        parts = urlsplit((url or '').strip())
        if parts.scheme.lower() not in ('http', 'https') or not parts.hostname:
            raise ValueError('Enter a valid http:// or https:// forum URL.')
        path = parts.path or '/'
        if path.endswith('forum.php'):
            path = path[:-len('forum.php')]
        if not path.endswith('/'):
            path += '/'
        return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, '', ''))

    # -- events ---------------------------------------------------------

    def log(self, message):
        self.event('log', message)

    def emit_stats(self, phase, pending=0, current=''):
        self.event('stats', {
            'phase': phase,
            'forums': len(self.forums),
            'threads': len(self.archived),
            'threads_total': len(self.threads),
            'posts': self.posts_count,
            'attachments': self.attachment_count,
            'media': self.media_count,
            'pages': len(self.archived),
            'assets': self.attachment_count + self.media_count,
            'bytes': (self.fetcher.bytes if self.fetcher else 0) + self.loaded_bytes,
            'pending': pending,
            'errors': self.error_count,
            'current': current,
        })

    def record_error(self, url, kind, exc):
        message = str(exc)
        self.error_count += 1
        record = {
            'time': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'kind': kind,
            'url': url,
            'error': message,
        }
        self.errors.append(record)
        self.append_jsonl(self.state_dir / 'errors.jsonl', record)

    def append_jsonl(self, path, record):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a', encoding='utf-8') as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + '\n')

    # -- state ----------------------------------------------------------

    def _read_jsonl(self, path):
        if not path.exists():
            return []
        records = []
        for line in path.read_text(encoding='utf-8', errors='replace').splitlines():
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return records

    def prepare(self):
        if self.options.delay < 0:
            raise ValueError('Delay cannot be negative.')
        for directory in (self.root, self.threads_dir, self.forums_dir, self.attachments_dir,
                          self.media_dir, self.state_dir):
            directory.mkdir(parents=True, exist_ok=True)
        if self.options.keep_raw:
            self.raw_dir.mkdir(parents=True, exist_ok=True)
        self.fetcher = Fetcher(self.options, self.event, self.cancel)
        count = self.fetcher.load_cookies(self.options.cookies)
        if self.options.cookies:
            self.log(f'Loaded {count} cookie(s) for {self.host}.')
        if self.options.resume:
            self.load_state()
            if self.archived:
                self.log(f'Resuming: {len(self.archived)} thread(s) already archived.')

    def load_state(self):
        historical_errors = self._read_jsonl(self.state_dir / 'errors.jsonl')
        self.error_count = len(historical_errors)
        self.errors = historical_errors[-500:]

        thread_records = {}
        for record in self._read_jsonl(self.state_dir / 'threads.jsonl'):
            if record.get('thread_id'):
                thread_records[int(record['thread_id'])] = record
        for tid, record in thread_records.items():
            path = self.root / (record.get('path') or '')
            if path.exists():
                self.archived[tid] = record
                self.posts_count += int(record.get('post_count') or 0)

        attachment_records = {}
        for record in self._read_jsonl(self.state_dir / 'attachments.jsonl'):
            if record.get('id'):
                attachment_records[int(record['id'])] = record
        for aid, record in attachment_records.items():
            path = self.root / (record.get('path') or '')
            if path.exists():
                attachment = Attachment(
                    id=aid, url=record.get('url', ''), filename=record.get('filename', ''),
                    path=path, size=int(record.get('size') or 0),
                    content_type=record.get('content_type', ''), sha256=record.get('sha256', ''),
                )
                self.attachments[aid] = attachment
                self.attachment_count += 1
                self.loaded_bytes += attachment.size

        media_records = {}
        for record in self._read_jsonl(self.state_dir / 'media.jsonl'):
            if record.get('url'):
                media_records[record['url']] = record
        for url, record in media_records.items():
            path = self.root / (record.get('path') or '')
            if path.exists():
                self.media[url] = path
                self.media_count += 1
                self.loaded_bytes += int(record.get('size') or 0)

    # -- HTTP helpers ---------------------------------------------------

    def fetch_soup(self, url, kind='page', referer=None):
        resource = self.fetcher.get(url, limit=PAGE_BODY_LIMIT, kind=kind, referer=referer)
        if 'html' not in resource.content_type and 'xml' not in resource.content_type:
            raise FetchError(f'Expected HTML, got {resource.content_type or "unknown"}', url=url)
        text = decode_html(resource.body, resource.headers.get('Content-Type', ''))
        soup = BeautifulSoup(text, 'html.parser')
        self.check_logged_in(soup, url)
        return soup, text

    def check_logged_in(self, soup, url):
        if soup.select_one('input[name="vb_login_username"]') and not soup.select_one(
                'a[href*="login.php?do=logout"]'):
            raise LoginError(
                'The forum session is no longer logged in. Export fresh cookies from '
                'your browser (while logged in) and run again; completed threads resume.'
            )

    def login(self):
        soup, _text = self.fetch_soup(self.root_url, 'login check')
        logged_out = soup.select_one('a[href*="login.php?do=logout"]')
        if not logged_out and not soup.select_one('#toplinks .welcomelink'):
            raise LoginError(
                'The cookie file does not contain a logged-in forum session. '
                'Open the forum in your browser, log in, and export cookies again.'
            )
        title = soup.title.get_text(strip=True) if soup.title else ''
        title = re.sub(r'\s*-\s*Powered by vBulletin.*$', '', title, flags=re.I).strip()
        if title:
            self.site_title = title
        username = text_of(soup.select_one('#toplinks .welcomelink a')) or text_of(
            soup.select_one('#toplinks a[href*="member.php?"]'))
        self.log(f'Logged in to {self.site_title}' + (f' as {username}' if username else '') + '.')
        self.emit_stats('login')

    # -- discovery ------------------------------------------------------

    @staticmethod
    def parse_forum_links(soup):
        links = {}
        for anchor in soup.select('a[href*="forumdisplay.php?"]'):
            href = anchor.get('href') or ''
            if 'do=' in href:
                continue
            fid = extract_forum_id(href)
            if not fid:
                continue
            name = text_of(anchor)
            if fid not in links or (name and len(name) > len(links[fid])):
                links[fid] = name
        return links

    @staticmethod
    def page_info(soup, page_number=1, default_per=20):
        text = soup.get_text(' ', strip=True)
        pages = 1
        match = re.search(r'Page\s+\d+\s+of\s+(\d+)', text)
        if match:
            pages = max(pages, int(match.group(1)))
        total = None
        per_page = None
        match = re.search(r'(?:Threads|Results|Posts)\s+(\d+)\s+to\s+(\d+)\s+of\s+([\d,]+)', text)
        if match:
            start, end = int(match.group(1)), int(match.group(2))
            total = int(match.group(3).replace(',', ''))
            per_page = end if start == 1 else end - start + 1
            if per_page > 0 and total > 0:
                pages = max(pages, math.ceil(total / per_page))
        # Only pagination controls, not the per-thread "N Pages" links inside
        # a forum listing (those would inflate the forum page count).
        for anchor in soup.select('form.pagination a[href*="/page"], #pagination_top a[href*="/page"]'):
            page_match = re.search(r'/page(\d+)', anchor.get('href') or '')
            if page_match:
                pages = max(pages, int(page_match.group(1)))
        if pages < 1:
            pages = 1
        return pages, total, per_page or default_per

    def parse_forum_page(self, soup, fid):
        title = ''
        if soup.title:
            title = re.sub(r'\s*-\s*Page\s+\d+.*$', '', soup.title.get_text(strip=True), flags=re.I)
            title = re.sub(r'\s*-\s*Powered by vBulletin.*$', '', title, flags=re.I).strip()
        crumbs = []
        for item in soup.select('#breadcrumb li.navbit, #breadcrumb li.lastnavbit'):
            anchor = item.find('a', href=True)
            name = text_of(item)
            if not name:
                continue
            item_fid = extract_forum_id(anchor['href']) if anchor else None
            crumbs.append({'id': item_fid, 'name': name})
        current_name = crumbs[-1]['name'] if crumbs and crumbs[-1].get('id') is None else title
        parent_id = None
        for crumb in reversed(crumbs[:-1] if crumbs and crumbs[-1].get('id') is None else crumbs):
            if crumb.get('id') and crumb['id'] != fid:
                parent_id = crumb['id']
                break
        description = ''
        desc_node = soup.select_one('p.forumdescription')
        if desc_node:
            description = text_of(desc_node)
        pages, total, per_page = self.page_info(soup, 1, 20)
        subforums = {}
        for anchor in soup.select('#forumbits h2.forumtitle a[href*="forumdisplay.php?"]'):
            sub_id = extract_forum_id(anchor.get('href') or '')
            if sub_id and sub_id != fid:
                subforums[sub_id] = text_of(anchor)
        return {
            'id': fid,
            'name': current_name or title or f'Forum {fid}',
            'description': description,
            'parent_id': parent_id,
            'breadcrumb': crumbs,
            'thread_total': total or 0,
            'pages': pages,
            'per_page': per_page,
            'subforums': subforums,
            'url': f'{self.base_url}forumdisplay.php?{fid}-x',
        }

    @staticmethod
    def parse_thread_list(soup):
        threads = []
        for item in soup.select('li.threadbit'):
            match = re.search(r'thread_(\d+)', item.get('id') or '')
            if not match:
                continue
            tid = int(match.group(1))
            anchor = item.select_one('a.title') or item.select_one('h3.threadtitle a')
            if not anchor:
                for candidate in item.select('a[href*="showthread.php"]'):
                    if 'lastpostdate' not in (candidate.get('class') or []):
                        anchor = candidate
                        break
            if not anchor:
                continue
            href = anchor.get('href') or ''
            if 'announcement.php' in href:
                continue
            title = text_of(anchor) or f'Thread {tid}'
            classes = item.get('class') or []
            stats = text_of(item.select_one('ul.threadstats'))
            replies_match = re.search(r'Replies:\s*([\d,]+)', stats)
            views_match = re.search(r'Views:\s*([\d,]+)', stats)
            author = text_of(item.select_one('div.threadmeta .username') or item.select_one('.username'))
            last_post = text_of(item.select_one('dl.threadlastpost dd')) or text_of(
                item.select_one('a.lastpostdate'))
            date_match = re.search(r'\d{1,2}-\d{1,2}-\d{4},?\s*\d{1,2}:\d{2}\s*[AP]M', last_post)
            if date_match:
                last_post = date_match.group(0)
            threads.append({
                'thread_id': tid,
                'title': title,
                'url': href,
                'sticky': any('sticky' in c for c in classes),
                'closed': any(c in {'lock', 'closed'} for c in classes),
                'has_attachments': any('attachments' in c for c in classes),
                'replies': int(replies_match.group(1).replace(',', '')) if replies_match else 0,
                'views': int(views_match.group(1).replace(',', '')) if views_match else 0,
                'author': author,
                'last_post': last_post,
            })
        return threads

    def discover(self):
        self.log('Discovering forums and threads…')
        try:
            soup, _text = self.fetch_soup(self.root_url, 'forum index')
        except Cancelled:
            return
        queue = list(self.parse_forum_links(soup).items())
        if self.options.forum_ids:
            allowed = set(self.options.forum_ids)
            queue = [(fid, name) for fid, name in queue if fid in allowed]
            self.log(f'Restricting discovery to forum(s): {", ".join(map(str, sorted(allowed)))}')
        queued = {fid for fid, _ in queue}
        if not queue:
            raise ArchiveError('No forums were found on the forum index.')

        while queue and not self.cancel.is_set():
            fid, name = queue.pop(0)
            queued.discard(fid)
            if fid in self.forums:
                continue
            try:
                page, _ = self.fetch_soup(f'{self.base_url}forumdisplay.php?{fid}-x', 'forum')
                info = self.parse_forum_page(page, fid)
                if not info['name'] or info['name'].strip().lower() in {'vbulletin message', 'error'}:
                    info['name'] = name or f'Forum {fid}'
                self.forums[fid] = info
            except Cancelled:
                return
            except (FetchError, ValueError) as exc:
                self.record_error(f'{self.base_url}forumdisplay.php?{fid}-x', 'forum', exc)
                self.log(f'SKIP forum {fid}: {exc}')
                continue

            for sub_id, sub_name in info.get('subforums', {}).items():
                if self.options.forum_ids and sub_id not in self.options.forum_ids:
                    continue
                if sub_id not in self.forums and sub_id not in queued:
                    queue.append((sub_id, sub_name))
                    queued.add(sub_id)

            collected = 0
            for page_number in range(1, info['pages'] + 1):
                if self.cancel.is_set():
                    break
                try:
                    if page_number == 1:
                        current = page
                    else:
                        current, _ = self.fetch_soup(
                            f'{self.base_url}forumdisplay.php?{fid}-x/page{page_number}', 'forum page')
                    for record in self.parse_thread_list(current):
                        tid = record['thread_id']
                        if tid in self.threads:
                            continue
                        record.update({
                            'forum_id': fid,
                            'forum_name': info['name'],
                            'order': len(self.threads),
                            'url': f'{self.base_url}showthread.php?{tid}-x',
                        })
                        self.threads[tid] = record
                        self.ordered_threads.append(tid)
                        collected += 1
                except (FetchError, ValueError) as exc:
                    self.record_error(f'{self.base_url}forumdisplay.php?{fid}-x/page{page_number}',
                                      'forum page', exc)
                    self.log(f'SKIP forum {fid} page {page_number}: {exc}')
                    break
                except Cancelled:
                    return
            expected = info.get('thread_total') or 0
            suffix = f' ({expected} listed)' if expected else ''
            self.log(f'FORUM {fid} {info["name"]}: {collected} thread(s) discovered{suffix}')
            self.emit_stats('discover', pending=len(self.threads))

        self.thread_paths = {
            tid: self.thread_path(record['forum_id'], tid, record['title'])
            for tid, record in self.threads.items()
        }
        self.forum_paths = {
            fid: self.forum_path(fid, info['name']) for fid, info in self.forums.items()
        }
        (self.state_dir / 'forums.json').write_text(
            json.dumps(list(self.forums.values()), indent=2, ensure_ascii=False), encoding='utf-8')
        (self.state_dir / 'threads_index.json').write_text(
            json.dumps(list(self.threads.values()), indent=2, ensure_ascii=False), encoding='utf-8')
        self.log(f'Discovered {len(self.threads)} thread(s) in {len(self.forums)} forum(s).')
        self.emit_stats('discover')

    # -- thread archiving ----------------------------------------------

    def thread_path(self, forum_id, thread_id, title):
        return self.threads_dir / str(forum_id) / f'{thread_id}-{safe_slug(title)}.html'

    def forum_path(self, forum_id, title):
        return self.forums_dir / f'{forum_id}-{safe_slug(title)}.html'

    def relpath(self, target, from_path):
        if target is None:
            return None
        return Path(os.path.relpath(target, from_path.parent)).as_posix()

    def archive(self):
        records = [self.threads[tid] for tid in self.ordered_threads if tid in self.threads]
        if self.options.thread_limit and self.options.thread_limit > 0:
            records = records[:self.options.thread_limit]
        total = len(records)
        self.log(f'Archiving {total} thread(s)…')
        for index, record in enumerate(records, 1):
            if self.cancel.is_set():
                break
            tid = record['thread_id']
            existing = self.archived.get(tid)
            if existing and (self.root / existing.get('path', '')).exists():
                if index % 25 == 0 or index == total:
                    self.log(f'[{index}/{total}] already archived: {record["title"][:70]}')
                self.emit_stats('archive', pending=total - index, current=record['title'])
                continue
            try:
                summary = self.archive_thread(record, index, total)
                self.log(f'[{index}/{total}] {record["title"][:70]} '
                         f'({summary["post_count"]} posts, {summary["attachment_count"]} files)')
            except Cancelled:
                break
            except LoginError:
                raise
            except (FetchError, ValueError, OSError) as exc:
                self.record_error(record['url'], 'thread', exc)
                self.log(f'[{index}/{total}] FAILED {record["title"][:60]}: {exc}')
            self.emit_stats('archive', pending=total - index, current=record['title'])
        self.log(f'Archive phase finished: {len(self.archived)}/{total} thread(s) on disk.')

    def archive_thread(self, record, index, total):
        tid = record['thread_id']
        url = f'{self.base_url}showthread.php?{tid}-x'
        soup, raw_text = self.fetch_soup(url, 'thread', referer=self.root_url)
        meta = self.parse_thread_meta(soup, record)
        path = self.thread_path(record['forum_id'], tid, meta['title'])
        self.thread_paths[tid] = path
        thread = {
            'thread_id': tid,
            'forum_id': record['forum_id'],
            'forum_name': meta.get('forum_name') or record.get('forum_name', ''),
            'title': meta['title'],
            'url': url,
            'path': path.relative_to(self.root).as_posix(),
            'tags': meta.get('tags', []),
            'poll': meta.get('poll'),
            'first_post_date': meta.get('first_post_date', ''),
            'last_post_date': meta.get('last_post_date', ''),
        }
        pages = meta['pages']
        posts = []
        seen_posts = set()
        for page_number in range(1, pages + 1):
            if self.cancel.is_set():
                raise Cancelled('Cancelled')
            if page_number == 1:
                page_soup = soup
                page_raw = raw_text
            else:
                try:
                    page_soup, page_raw = self.fetch_soup(
                        f'{self.base_url}showthread.php?{tid}-x/page{page_number}', 'thread page',
                        referer=url)
                except (FetchError, OSError) as exc:
                    self.record_error(f'{self.base_url}showthread.php?{tid}-x/page{page_number}',
                                      'thread page', exc)
                    self.log(f'  partial thread {tid}: page {page_number} failed: {exc}')
                    break
            added = 0
            for post in self.parse_posts(page_soup, thread, page_number, len(posts)):
                if post['post_id'] in seen_posts:
                    continue
                seen_posts.add(post['post_id'])
                posts.append(post)
                added += 1
            if page_number > 1 and added == 0:
                break
            if self.options.keep_raw:
                raw_path = self.raw_dir / str(tid) / f'page-{page_number}.html'
                self.write_text_atomic(raw_path, page_raw)
        if not posts:
            raise ValueError('No posts found (deleted thread or permission denied).')
        thread['posts'] = posts
        thread['pages'] = pages
        thread['post_count'] = len(posts)
        thread['attachment_count'] = sum(len(p['attachments']) for p in posts)
        thread['first_post_date'] = posts[0].get('date', '')
        thread['last_post_date'] = posts[-1].get('date', '')
        thread['archived_at'] = datetime.now(timezone.utc).isoformat(timespec='seconds')

        json_path = path.with_suffix('.json')
        self.write_text_atomic(json_path, json.dumps(thread, indent=1, ensure_ascii=False))
        page_html = self.render_thread(thread)
        self.write_text_atomic(path, page_html)

        summary = {
            'thread_id': tid,
            'forum_id': record['forum_id'],
            'forum_name': thread['forum_name'],
            'title': thread['title'],
            'url': url,
            'path': path.relative_to(self.root).as_posix(),
            'json_path': json_path.relative_to(self.root).as_posix(),
            'author': posts[0].get('author', ''),
            'post_count': len(posts),
            'attachment_count': thread['attachment_count'],
            'archived_at': thread['archived_at'],
        }
        self.archived[tid] = summary
        self.posts_count += len(posts)
        self.append_jsonl(self.state_dir / 'threads.jsonl', summary)
        return summary

    def parse_thread_meta(self, soup, record):
        title = ''
        anchor = soup.select_one('span.threadtitle a')
        if anchor:
            title = text_of(anchor)
        if not title and soup.title:
            title = re.sub(r'\s*-\s*Page\s+\d+.*$', '', soup.title.get_text(strip=True), flags=re.I)
            title = re.sub(r'\s*-\s*Powered by vBulletin.*$', '', title, flags=re.I).strip()
        if not title:
            title = record.get('title') or f'Thread {record["thread_id"]}'
        forum_name = record.get('forum_name', '')
        crumbs = []
        for item in soup.select('#breadcrumb li.navbit, #breadcrumb li.lastnavbit'):
            name = text_of(item)
            if name:
                crumbs.append(name)
        if len(crumbs) >= 2:
            forum_name = crumbs[-1] if crumbs[-1] != title else crumbs[-2]
        pages, total, per_page = self.page_info(soup, 1, 10)
        tags = []
        for link in soup.select('a[href*="tags="], a[href*="tag="]'):
            value = text_of(link)
            if value and value not in tags:
                tags.append(value)
        poll = None
        poll_node = soup.select_one('.poll, div[id^="poll_"], #poll_container')
        if poll_node:
            poll_soup = BeautifulSoup(str(poll_node), 'html.parser')
            self.sanitize_simple(poll_soup)
            options = [text_of(item) for item in poll_soup.select('li') if text_of(item)]
            poll = {'question': text_of(poll_soup.select_one('h3, .pollquestion')), 'options': options,
                    'html': str(poll_soup)}
        return {
            'title': title,
            'forum_name': forum_name,
            'tags': tags,
            'poll': poll,
            'pages': pages,
            'total_posts': total,
            'per_page': per_page,
            'first_post_date': '',
            'last_post_date': '',
        }

    def parse_posts(self, soup, thread, page_number, start_index):
        elements = soup.select('li.postcontainer')
        if not elements:
            elements = soup.select('div.postcontainer')
        if not elements:
            elements = [node for node in soup.select('[id^="post_"]')
                        if node.select_one('.postbody, .postcontent')]
        posts = []
        for offset, item in enumerate(elements):
            post_id_match = re.search(r'post_(\d+)', item.get('id') or '')
            if not post_id_match:
                post_id_match = re.search(r'post_message_(\d+)', str(item))
            post_id = int(post_id_match.group(1)) if post_id_match else 0
            if not post_id:
                post_id = page_number * 100000 + offset
            content_node = item.select_one(f'#post_message_{post_id}') or item.select_one(
                '.postcontent') or item.select_one('.content')
            if not content_node:
                continue
            author_node = item.select_one('.userinfo .username') or item.select_one('.username')
            author = text_of(author_node)
            author_href = author_node.get('href') if author_node else ''
            author_id = None
            if author_href:
                match = re.search(r'(?:member\.php\?|u=)(\d+)', author_href)
                author_id = int(match.group(1)) if match else None
            user_info = {}
            extra = item.select_one('dl.userinfo_extra')
            if extra:
                terms = extra.find_all('dt')
                values = extra.find_all('dd')
                for term, value in zip(terms, values):
                    key = text_of(term)
                    if key:
                        user_info[key] = text_of(value)
            date_node = item.select_one('.postdate .date') or item.select_one('.postdate')
            date_text = text_of(date_node)
            number_node = item.select_one('a.postcounter')
            number_text = text_of(number_node)
            number_match = re.search(r'#?(\d+)', number_text)
            post_number = int(number_match.group(1)) if number_match else start_index + offset + 1
            title_node = item.select_one('.postrow h2.title') or item.select_one('h2.title')
            post_title = text_of(title_node)
            edited_node = item.select_one('.lastedited')
            edited = text_of(edited_node)
            signature_html = ''
            signature_node = item.select_one('blockquote.signature')
            if signature_node:
                sig_soup = BeautifulSoup(str(signature_node), 'html.parser')
                self.sanitize_simple(sig_soup)
                signature_html = str(sig_soup)
            avatar_node = item.select_one('.postuseravatar img')
            avatar_url = urljoin(self.base_url, avatar_node['src']) if avatar_node and avatar_node.get('src') else ''

            frag = BeautifulSoup(str(content_node), 'html.parser')
            used = self.rewrite_content(frag, thread, post_id, download=True)
            attachments = [self.attachment_json(att) for att in used.values()]
            posts.append({
                'post_id': post_id,
                'post_number': post_number,
                'author': author,
                'author_id': author_id,
                'author_url': urljoin(self.base_url, author_href) if author_href else '',
                'user_title': text_of(item.select_one('.usertitle')),
                'user_info': user_info,
                'date': date_text,
                'title': post_title,
                'content_html': str(frag),
                'content_text': frag.get_text('\n', strip=True),
                'attachments': attachments,
                'signature_html': signature_html,
                'edited': edited,
                'avatar_url': avatar_url,
                'page': page_number,
                'url': f'{self.base_url}showthread.php?p={post_id}#post{post_id}',
            })
        return posts

    # -- content rewriting ---------------------------------------------

    def sanitize_simple(self, soup):
        for tag in soup.find_all(['script', 'style', 'link', 'meta', 'base']):
            tag.decompose()
        for tag in soup.find_all(['iframe', 'object', 'embed']):
            tag.decompose()
        for tag in soup.find_all(['input', 'button', 'textarea', 'select']):
            tag.decompose()
        for form in soup.find_all('form'):
            form.unwrap()
        for tag in soup.find_all(True):
            for attr in list(tag.attrs):
                if attr.lower().startswith('on'):
                    del tag[attr]
            style = (tag.get('style') or '').lower()
            if 'expression(' in style or 'javascript:' in style:
                del tag['style']
        for anchor in soup.find_all('a', href=True):
            href = (anchor.get('href') or '').strip()
            if href.lower().startswith(('javascript:', 'data:', 'vbscript:', 'file:')):
                del anchor['href']
            elif href and not href.startswith('#'):
                anchor['href'] = scrub_url(urljoin(self.base_url, href))
        for image in soup.find_all('img', src=True):
            src = (image.get('src') or '').strip()
            if src and not src.startswith('data:'):
                image['src'] = urljoin(self.base_url, src)

    def is_forum_url(self, url):
        return (urlsplit(url).hostname or '').lower() == self.host.lower()

    def rewrite_content(self, frag, thread, post_id, download=True):
        used = {}
        thread_path = self.thread_paths.get(thread['thread_id']) or self.root / thread['path']
        for tag in frag.find_all(['script', 'style', 'link', 'meta', 'base']):
            tag.decompose()
        for tag in frag.find_all(['iframe', 'object', 'embed']):
            src = tag.get('src') or tag.get('data') or ''
            if src:
                absolute = urljoin(self.base_url, src)
                link = frag.new_tag('a', href=absolute)
                link.string = f'Embedded content: {urlsplit(absolute).hostname or absolute}'
                paragraph = frag.new_tag('p')
                paragraph['class'] = 'embed'
                paragraph.append(link)
                tag.replace_with(paragraph)
            else:
                tag.decompose()
        for tag in frag.find_all(['input', 'button', 'textarea', 'select']):
            tag.decompose()
        for form in frag.find_all('form'):
            form.unwrap()
        for tag in frag.find_all(True):
            for attr in list(tag.attrs):
                if attr.lower().startswith('on'):
                    del tag[attr]
            style = (tag.get('style') or '').lower()
            if 'expression(' in style or 'javascript:' in style:
                del tag['style']
            if tag.has_attr('srcset'):
                del tag['srcset']
            if tag.has_attr('contenteditable'):
                del tag['contenteditable']

        refs = {}
        for anchor in frag.select('a[href*="attachment.php"]'):
            absolute = urljoin(self.base_url, anchor.get('href') or '')
            aid = extract_attachment_id(absolute)
            if not aid or not self.is_forum_url(absolute):
                continue
            image = anchor.find('img')
            alt = image.get('alt', '') if image else ''
            refs.setdefault(aid, {
                'url': absolute,
                'filename': self.filename_from_alt(alt),
            })
        for image in frag.select('img[src*="attachment.php"]'):
            absolute = urljoin(self.base_url, image.get('src') or '')
            aid = extract_attachment_id(absolute)
            if not aid or not self.is_forum_url(absolute):
                continue
            alt = image.get('alt', '')
            refs.setdefault(aid, {
                'url': absolute,
                'filename': self.filename_from_alt(alt),
            })
        if download and self.options.include_attachments:
            for aid, ref in refs.items():
                used[aid] = self.store_attachment(aid, ref['url'], ref.get('filename', ''),
                                                  thread.get('url', ''))

        for image in frag.find_all('img'):
            src = (image.get('src') or '').strip()
            if not src:
                image.decompose()
                continue
            if src.startswith('data:'):
                continue
            if src.lower().startswith(('javascript:', 'vbscript:', 'file:')):
                image.decompose()
                continue
            absolute = urljoin(self.base_url, src)
            aid = extract_attachment_id(absolute)
            if aid and self.is_forum_url(absolute):
                attachment = used.get(aid) or self.attachments.get(aid)
                if download and self.options.include_attachments and attachment is None:
                    attachment = self.store_attachment(aid, absolute, self.filename_from_alt(
                        image.get('alt', '')), thread.get('url', ''))
                    used[aid] = attachment
                if attachment and attachment.path:
                    image['src'] = self.relpath(attachment.path, thread_path)
                else:
                    image['src'] = absolute
            elif download and self.options.download_images and self.options.external_images:
                local = self.store_media(absolute, thread.get('url', ''))
                image['src'] = self.relpath(local, thread_path) if local else absolute
            else:
                image['src'] = scrub_url(absolute)
            image['loading'] = 'lazy'
            if image.has_attr('srcset'):
                del image['srcset']

        for anchor in frag.find_all('a'):
            href = (anchor.get('href') or '').strip()
            if not href:
                continue
            if href.startswith('#'):
                continue
            lower = href.lower()
            if lower.startswith(('javascript:', 'data:', 'vbscript:', 'file:')):
                del anchor['href']
                continue
            absolute = urljoin(self.base_url, href)
            if lower.startswith(('mailto:', 'tel:')):
                continue
            aid = extract_attachment_id(absolute)
            if aid and self.is_forum_url(absolute):
                attachment = used.get(aid) or self.attachments.get(aid)
                if attachment is None and download and self.options.include_attachments:
                    attachment = self.store_attachment(aid, absolute, '', thread.get('url', ''))
                    used[aid] = attachment
                if attachment and attachment.path:
                    anchor['href'] = self.relpath(attachment.path, thread_path)
                    if not anchor.find('img'):
                        label = attachment.filename or f'attachment {aid}'
                        anchor.string = f'[file] {label} ({human_size(attachment.size)})'
                else:
                    anchor['href'] = absolute
                continue
            tid = extract_thread_id(absolute)
            if tid:
                anchor['href'] = self.thread_link(tid, absolute, thread_path, thread['thread_id'])
                continue
            fid = extract_forum_id(absolute)
            if fid and 'forumdisplay.php' in absolute:
                target = self.forum_paths.get(fid)
                if target:
                    anchor['href'] = self.relpath(target, thread_path)
                else:
                    anchor['href'] = absolute
                continue
            if absolute.startswith(('http://', 'https://')):
                anchor['href'] = scrub_url(absolute)
                anchor['target'] = '_blank'
                anchor['rel'] = 'noopener'
            else:
                anchor['href'] = absolute

        for tag in frag.find_all(['video', 'audio', 'source']):
            src = tag.get('src')
            if src:
                tag['src'] = urljoin(self.base_url, src)
            if tag.has_attr('autoplay'):
                del tag['autoplay']
        return used

    def thread_link(self, target_tid, absolute, thread_path, current_tid):
        fragment = urlsplit(absolute).fragment
        if not fragment:
            match = re.search(r'[?&]p=(\d+)', absolute)
            if match:
                fragment = f'post{match.group(1)}'
        if target_tid == current_tid and fragment:
            return '#' + fragment
        target = self.thread_paths.get(target_tid)
        if not target:
            return absolute
        link = self.relpath(target, thread_path)
        return f'{link}#{fragment}' if fragment else link

    @staticmethod
    def filename_from_alt(alt):
        if not alt:
            return ''
        match = re.search(r'Name:\s*([^\r\n]+)', alt)
        return match.group(1).strip() if match else ''

    # -- binary storage -------------------------------------------------

    def disk_allows(self, size=0):
        if self.options.max_total_gb and self.fetcher.bytes >= self.options.max_total_gb * 1024 ** 3:
            if not self.binary_disabled:
                self.log('Maximum archive size reached; keeping text and linking files online.')
                self.binary_disabled = True
            return False
        free = shutil.disk_usage(self.root).free
        if free - size < self.options.reserve_gb * 1024 ** 3:
            if not self.binary_disabled:
                self.log('Low disk space; keeping text and linking remaining files online.')
                self.binary_disabled = True
            return False
        return not self.binary_disabled

    def store_attachment(self, aid, url, fallback_name='', referer=''):
        if not self.options.include_attachments:
            return Attachment(id=aid, url=url, filename=fallback_name, error='attachments disabled')
        if not self.is_forum_url(url):
            return Attachment(id=aid, url=url, filename=fallback_name,
                              error='external attachment left online')
        existing = self.attachments.get(aid)
        if existing and existing.path and existing.path.exists():
            return existing
        if existing and existing.error:
            return existing
        if not self.disk_allows():
            attachment = Attachment(id=aid, url=url, filename=fallback_name, error='insufficient space')
            self.attachments[aid] = attachment
            return attachment
        parts = urlsplit(url)
        query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
                 if key.lower() != 'thumb']
        clean_url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ''))
        try:
            resource = self.fetcher.get(
                clean_url, limit=self.options.max_attachment_mb * 1024 ** 2,
                kind='attachment', referer=referer or self.root_url, same_host=True,
                deadline=180, retries=2)
        except Cancelled:
            raise
        except (FetchError, OSError) as exc:
            attachment = Attachment(id=aid, url=clean_url, filename=fallback_name, error=str(exc))
            self.attachments[aid] = attachment
            self.record_error(clean_url, 'attachment', exc)
            return attachment
        if 'html' in resource.content_type or resource.body.lstrip()[:15].lower().startswith(b'<!doctype html'):
            attachment = Attachment(id=aid, url=clean_url, filename=fallback_name,
                                    error='server returned HTML (login or permission problem)')
            self.attachments[aid] = attachment
            self.record_error(clean_url, 'attachment', attachment.error)
            return attachment
        mime = resource.content_type or 'application/octet-stream'
        name = parse_disposition_filename(resource.headers, fallback_name)
        if not name:
            url_name = unquote(Path(urlsplit(clean_url).path).name)
            if url_name and url_name.lower() != 'attachment.php':
                name = url_name
        if not name:
            name = f'attachment-{aid}'
        if '.' not in name:
            name += mimetypes.guess_extension(mime) or '.bin'
        name = safe_filename(name, f'attachment-{aid}')
        path = self.attachments_dir / f'{aid}-{name}'
        if path.exists() and path.stat().st_size == len(resource.body):
            self.write_attachment_state(aid, clean_url, path, len(resource.body), mime,
                                        hashlib.sha256(resource.body).hexdigest())
            attachment = Attachment(id=aid, url=clean_url, filename=name, path=path,
                                    size=len(resource.body), content_type=mime,
                                    sha256=hashlib.sha256(resource.body).hexdigest())
        else:
            digest = hashlib.sha256(resource.body).hexdigest()
            self.write_bytes_atomic(path, resource.body)
            self.write_attachment_state(aid, clean_url, path, len(resource.body), mime, digest)
            attachment = Attachment(id=aid, url=clean_url, filename=name, path=path,
                                    size=len(resource.body), content_type=mime, sha256=digest)
            self.attachment_count += 1
        self.attachments[aid] = attachment
        return attachment

    def write_attachment_state(self, aid, url, path, size, mime, digest):
        record = {
            'id': aid, 'url': url, 'filename': path.name.split('-', 1)[-1],
            'path': path.relative_to(self.root).as_posix(), 'size': size,
            'content_type': mime, 'sha256': digest,
        }
        self.append_jsonl(self.state_dir / 'attachments.jsonl', record)

    def store_media(self, url, referer=''):
        if url in self.media:
            return self.media[url]
        parts = urlsplit(url)
        if parts.scheme not in ('http', 'https') or (parts.hostname or '').lower() == self.host:
            return None
        blocked = ('doubleclick', 'googletagmanager', 'google-analytics', 'facebook.com/tr',
                   'scorecardresearch', 'quantserve', 'statcounter', 'pixel.')
        media_host = (parts.hostname or '').lower()
        if any(host in media_host for host in blocked):
            return None
        known_cdn = any(host in media_host for host in (
            'tapatalk-cdn.com', 'staticflickr.com', 'imgur.com', 'fbcdn.net',
            'photobucket.com', 'googleusercontent.com', 'imgbb.com'))
        failure_limit = 5 if known_cdn else 2
        if self.media_failed_hosts.get(media_host, 0) >= failure_limit:
            return None
        if not self.disk_allows():
            return None
        try:
            resource = self.fetcher.get(
                url, limit=self.options.max_media_mb * 1024 ** 2, kind='media',
                referer=referer or self.root_url, same_host=False,
                deadline=40 if known_cdn else 20,
                retries=1, timeout=(5, 20) if known_cdn else (5, 10))
        except Cancelled:
            raise
        except (FetchError, OSError):
            self.media_errors += 1
            failures = self.media_failed_hosts.get(media_host, 0) + 1
            self.media_failed_hosts[media_host] = failures
            if failures == failure_limit:
                self.log(f'Image host {media_host} is timing out; leaving its remaining images online.')
            return None
        mime = resource.content_type or ''
        if not mime.startswith('image/'):
            self.media_errors += 1
            self.media_failed_hosts[media_host] = self.media_failed_hosts.get(media_host, 0) + 1
            return None
        raw_name = unquote(Path(parts.path).name) or 'image'
        name = safe_filename(raw_name, 'image')
        if '.' not in name:
            name += mimetypes.guess_extension(mime) or '.img'
        digest = hashlib.sha1(url.encode()).hexdigest()[:16]
        path = self.media_dir / f'{digest}-{name}'
        if not path.exists():
            self.write_bytes_atomic(path, resource.body)
            self.media_count += 1
            self.append_jsonl(self.state_dir / 'media.jsonl', {
                'url': url, 'path': path.relative_to(self.root).as_posix(),
                'size': len(resource.body), 'content_type': mime,
            })
        self.media[url] = path
        return path

    @staticmethod
    def attachment_json(attachment):
        if isinstance(attachment, Attachment):
            return {
                'id': attachment.id, 'url': attachment.url, 'filename': attachment.filename,
                'path': attachment.path.name if attachment.path else '',
                'size': attachment.size, 'content_type': attachment.content_type,
                'sha256': attachment.sha256, 'error': attachment.error,
            }
        return attachment

    @staticmethod
    def write_text_atomic(path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + '.part')
        temporary.write_text(text, encoding='utf-8')
        os.replace(temporary, path)

    @staticmethod
    def write_bytes_atomic(path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + '.part')
        temporary.write_bytes(data)
        os.replace(temporary, path)

    # -- rendering ------------------------------------------------------

    def render_thread(self, thread):
        path = self.root / thread['path']
        prefix = self.relpath(self.root / 'index.html', path)
        forum_path = self.forum_paths.get(thread['forum_id'])
        forum_link = self.relpath(forum_path, path) if forum_path else ''
        parts = []
        parts.append(self.html_head(thread['title'], 'thread'))
        parts.append('<body><div class="wrap">')
        parts.append('<nav class="breadcrumbs"><a href="' + html.escape(prefix) + '">Archive</a>')
        if forum_link:
            parts.append(' / <a href="' + html.escape(forum_link) + '">' + html.escape(thread['forum_name']) + '</a>')
        parts.append('</nav>')
        parts.append('<header class="thread-header">')
        parts.append('<h1>' + html.escape(thread['title']) + '</h1>')
        parts.append('<p class="meta">' + html.escape(thread['forum_name']) + ' · '
                     + f'{thread["post_count"]} posts · {thread["pages"]} page(s) · '
                     + html.escape(thread.get('first_post_date') or '') + '</p>')
        parts.append(f'<p class="source"><a href="{html.escape(thread["url"])}" target="_blank" rel="noopener">'
                     'View original thread</a></p>')
        parts.append('</header>')
        if thread.get('poll'):
            parts.append('<section class="poll"><h2>Poll</h2>' + thread['poll'].get('html', '') + '</section>')
        if thread.get('tags'):
            parts.append('<p class="tags">Tags: ' + ', '.join(html.escape(tag) for tag in thread['tags']) + '</p>')
        parts.append('<main class="posts">')
        for post in thread['posts']:
            parts.append(self.render_post(post, path))
        parts.append('</main>')
        parts.append('<footer class="thread-footer">')
        parts.append('<a href="' + html.escape(prefix) + '">All forums</a>')
        if forum_link:
            parts.append(' · <a href="' + html.escape(forum_link) + '">' + html.escape(thread['forum_name']) + '</a>')
        parts.append('</footer></div></body></html>')
        return '\n'.join(parts)

    def render_post(self, post, thread_path):
        parts = [f'<article class="post" id="post{post["post_id"]}">']
        parts.append('<header class="post-head">')
        parts.append(f'<span class="post-number">#{post["post_number"]}</span>')
        if post.get('author_url'):
            parts.append(f'<a class="author" href="{html.escape(post["author_url"])}" target="_blank" rel="noopener">'
                         f'{html.escape(post["author"] or "Unknown")}</a>')
        else:
            parts.append(f'<span class="author">{html.escape(post["author"] or "Unknown")}</span>')
        if post.get('user_title'):
            parts.append(f'<span class="user-title">{html.escape(post["user_title"])}</span>')
        parts.append(f'<time>{html.escape(post["date"])}</time>')
        parts.append(f'<a class="permalink" href="#post{post["post_id"]}">link</a>')
        parts.append('</header>')
        if post.get('user_info'):
            details = ' · '.join(f'{html.escape(k)}: {html.escape(v)}'
                                 for k, v in post['user_info'].items() if v)
            parts.append(f'<p class="user-info">{details}</p>')
        if post.get('title'):
            parts.append(f'<h2 class="post-title">{html.escape(post["title"])}</h2>')
        parts.append(f'<div class="content">{post["content_html"]}</div>')
        if post.get('attachments'):
            parts.append('<section class="attachments"><h3>Attachments</h3><ul>')
            for attachment in post['attachments']:
                if attachment.get('path'):
                    target = self.attachments_dir / attachment['path']
                    link = self.relpath(target, thread_path)
                    label = attachment.get('filename') or attachment['path']
                    size = human_size(attachment.get('size', 0))
                    parts.append(f'<li><a href="{html.escape(link)}">{html.escape(label)}</a> '
                                 f'<span class="size">{size}</span></li>')
                else:
                    parts.append(f'<li><a href="{html.escape(attachment.get("url", ""))}" target="_blank" '
                                 f'rel="noopener">{html.escape(attachment.get("filename") or "attachment")}</a> '
                                 f'<span class="size">not downloaded: {html.escape(attachment.get("error") or "")}</span></li>')
            parts.append('</ul></section>')
        if post.get('edited'):
            parts.append(f'<p class="edited">{html.escape(post["edited"])}</p>')
        if post.get('signature_html'):
            parts.append('<details class="signature"><summary>Signature</summary>'
                         + post['signature_html'] + '</details>')
        parts.append('</article>')
        return '\n'.join(parts)

    def render_forum_index(self, forum):
        path = self.forum_paths[forum['id']]
        prefix = self.relpath(self.root / 'index.html', path)
        forum_threads = [record for record in self.threads.values() if record['forum_id'] == forum['id']]
        forum_threads.sort(key=lambda item: (not item.get('sticky'), item.get('order', 0)))
        rows = []
        for record in forum_threads:
            summary = self.archived.get(record['thread_id'])
            if summary:
                link = self.relpath(self.root / summary['path'], path)
                title = f'<a href="{html.escape(link)}">{html.escape(record["title"])}</a>'
                counts = f'{summary.get("post_count", 0)} / {summary.get("attachment_count", 0)}'
            else:
                title = f'<a href="{html.escape(record["url"])}" target="_blank" rel="noopener">{html.escape(record["title"])}</a>'
                counts = '—'
            flags = ('<span class="flag">sticky</span> ' if record.get('sticky') else '') + \
                    ('<span class="flag">closed</span> ' if record.get('closed') else '')
            rows.append(
                '<tr data-search="' + html.escape((record["title"] + ' ' + record.get("author", '')).lower(), quote=True) + '">'
                f'<td>{flags}{title}</td><td>{html.escape(record.get("author", ""))}</td>'
                f'<td class="num">{record.get("replies", 0)}</td><td class="num">{record.get("views", 0)}</td>'
                f'<td class="num">{counts}</td><td>{html.escape(record.get("last_post", ""))}</td></tr>')
        archived_count = sum(1 for record in forum_threads if record['thread_id'] in self.archived)
        body = [self.html_head(forum['name'], 'index'), '<body><div class="wrap">',
                f'<nav class="breadcrumbs"><a href="{html.escape(prefix)}">Archive</a></nav>',
                f'<header class="forum-header"><h1>{html.escape(forum["name"])}</h1>',
                f'<p class="meta">{archived_count} of {len(forum_threads)} threads archived · '
                f'{forum.get("thread_total", 0)} listed on the live forum</p>',
                f'<p class="source"><a href="{html.escape(forum["url"])}" target="_blank" rel="noopener">'
                'View live forum</a></p></header>']
        if forum.get('description'):
            body.append(f'<p class="description">{html.escape(forum["description"])}</p>')
        body.append('<input id="filter" class="filter" placeholder="Filter threads…" autocomplete="off">')
        body.append('<table class="threads"><thead><tr><th>Thread</th><th>Author</th><th>Replies</th>'
                    '<th>Views</th><th>Posts / Files</th><th>Last post</th></tr></thead><tbody>')
        body.extend(rows)
        body.append('</tbody></table>')
        body.append('<script>const f=document.getElementById("filter");f.addEventListener("input",()=>{'
                    'const q=f.value.toLowerCase();document.querySelectorAll("tbody tr").forEach(r=>{'
                    'r.style.display=r.dataset.search.includes(q)?"":"none"})});</script>')
        body.append(f'<footer><a href="{html.escape(prefix)}">All forums</a></footer></div></body></html>')
        return '\n'.join(body)

    def render_root(self):
        total_archived = len(self.archived)
        total_attachments = self.attachment_count
        total_bytes = (self.fetcher.bytes if self.fetcher else 0) + self.loaded_bytes
        by_parent = {}
        for forum in self.forums.values():
            by_parent.setdefault(forum.get('parent_id'), []).append(forum)
        for group in by_parent.values():
            group.sort(key=lambda item: item['name'].casefold())

        def render_group(parent_id, depth=0):
            output = []
            for forum in by_parent.get(parent_id, []):
                forum_threads = [r for r in self.threads.values() if r['forum_id'] == forum['id']]
                archived = sum(1 for r in forum_threads if r['thread_id'] in self.archived)
                target = self.forum_paths.get(forum['id'])
                link = self.relpath(target, self.root / 'index.html') if target else '#'
                output.append(f'<li class="forum depth-{depth}"><a href="{html.escape(link)}">'
                              f'{html.escape(forum["name"])}</a> '
                              f'<span class="count">{archived}/{len(forum_threads)}</span>')
                children = by_parent.get(forum['id'])
                if children:
                    output.append('<ul>' + ''.join(render_group(forum['id'], depth + 1)) + '</ul>')
                output.append('</li>')
            return output

        body = [self.html_head(self.site_title, 'index'), '<body><div class="wrap">',
                '<header class="archive-header"><p class="eyebrow">OFFLINE FORUM ARCHIVE</p>',
                f'<h1>{html.escape(self.site_title)}</h1>',
                f'<p class="meta">{len(self.forums)} forums · {total_archived} threads · '
                f'{self.posts_count} posts · {total_attachments} attachments · {human_size(total_bytes)}</p>',
                f'<p class="meta">Generated {datetime.now().strftime("%Y-%m-%d %H:%M")} · '
                f'<a href="{html.escape(self.relpath(self.root / "all-threads.html", self.root / "index.html"))}">'
                'Browse all threads</a></p></header>']
        if self.binary_disabled:
            body.append('<p class="warning">Some files were not downloaded because the size or disk guard '
                        'was reached. Their original links remain in the thread pages.</p>')
        body.append('<main class="forum-tree"><h2>Forums</h2><ul>')
        body.extend(render_group(None))
        # Any forum whose parent was not discovered is still shown.
        shown = set()
        def mark(items):
            for item in items:
                shown.add(item['id'])
                mark(by_parent.get(item['id'], []))
        mark(by_parent.get(None, []))
        missing = [f for f in self.forums.values() if f['id'] not in shown]
        if missing:
            body.append('<li class="forum"><strong>Other forums</strong><ul>')
            for forum in sorted(missing, key=lambda item: item['name'].casefold()):
                target = self.forum_paths.get(forum['id'])
                link = self.relpath(target, self.root / 'index.html') if target else '#'
                body.append(f'<li class="forum"><a href="{html.escape(link)}">{html.escape(forum["name"])}</a></li>')
            body.append('</ul></li>')
        body.append('</ul></main>')
        body.append('<footer><p>Saved from the live forum with the member’s own login. '
                    'Links to profiles, searches, and unarchived pages open the live site.</p></footer>')
        body.append('</div></body></html>')
        return '\n'.join(body)

    def render_all_threads(self):
        threads = sorted(self.archived.values(), key=lambda item: (item.get('forum_name', '').casefold(),
                                                                   item.get('title', '').casefold()))
        rows = []
        for record in threads:
            path = self.root / record['path']
            link = self.relpath(path, self.root / 'all-threads.html')
            search = (record.get('title', '') + ' ' + record.get('forum_name', '') + ' ' +
                      record.get('author', '')).lower()
            rows.append(f'<tr data-search="{html.escape(search, quote=True)}">'
                        f'<td>{html.escape(record.get("forum_name", ""))}</td>'
                        f'<td><a href="{html.escape(link)}">{html.escape(record.get("title", ""))}</a></td>'
                        f'<td class="num">{record.get("post_count", 0)}</td>'
                        f'<td class="num">{record.get("attachment_count", 0)}</td></tr>')
        body = [self.html_head('All threads', 'index'), '<body><div class="wrap">',
                f'<nav class="breadcrumbs"><a href="{html.escape(self.relpath(self.root / "index.html", self.root / "all-threads.html"))}">Archive</a></nav>',
                f'<h1>All archived threads</h1><p class="meta">{len(threads)} threads</p>',
                '<input id="filter" class="filter" placeholder="Filter by title, forum, or author…" autocomplete="off">',
                '<table class="threads"><thead><tr><th>Forum</th><th>Thread</th><th>Posts</th><th>Files</th></tr></thead><tbody>']
        body.extend(rows)
        body.append('</tbody></table>')
        body.append('<script>const f=document.getElementById("filter");f.addEventListener("input",()=>{'
                    'const q=f.value.toLowerCase();document.querySelectorAll("tbody tr").forEach(r=>{'
                    'r.style.display=r.dataset.search.includes(q)?"":"none"})});</script>')
        body.append('</div></body></html>')
        return '\n'.join(body)

    @staticmethod
    def html_head(title, kind):
        return f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
:root{{--bg:#f5f3ee;--panel:#fff;--ink:#20242a;--muted:#66707c;--line:#ddd7cc;--accent:#9b4b2c;}}
*{{box-sizing:border-box}} body{{margin:0;background:var(--bg);color:var(--ink);
font:16px/1.65 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;}}
.wrap{{max-width:1080px;margin:0 auto;padding:28px 22px 70px;}}
a{{color:var(--accent);text-decoration:none}} a:hover{{text-decoration:underline}}
h1{{font-size:2rem;line-height:1.2;margin:.2em 0 .3em}} h2{{line-height:1.3}}
.breadcrumbs{{font-size:.85rem;color:var(--muted);margin-bottom:22px}}
.meta,.source,.description,.tags{{color:var(--muted);font-size:.92rem}}
.meta a{{color:var(--accent)}}
.eyebrow{{letter-spacing:.16em;font-size:.72rem;color:var(--muted);margin:0}}
.thread-header,.forum-header{{border-bottom:1px solid var(--line);padding-bottom:18px;margin-bottom:26px}}
.post{{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:20px 22px;margin:0 0 20px;
box-shadow:0 1px 2px rgba(0,0,0,.03)}}
.post-head{{display:flex;flex-wrap:wrap;align-items:baseline;gap:10px;border-bottom:1px solid var(--line);
padding-bottom:8px;margin-bottom:12px;font-size:.9rem;color:var(--muted)}}
.post-number{{font-weight:700;color:var(--accent)}} .author{{font-weight:700;color:var(--ink);font-size:1rem}}
.user-title{{font-style:italic}} .permalink{{margin-left:auto;font-size:.78rem}}
.post-title{{font-size:1.12rem;margin:.2em 0 .6em}}
.user-info{{color:var(--muted);font-size:.8rem;margin:0 0 10px}}
.content{{overflow-wrap:anywhere}} .content img{{max-width:100%;height:auto;border-radius:4px}}
.content blockquote{{margin:12px 0;padding:10px 16px;border-left:3px solid var(--line);background:#faf8f3;color:#404850}}
.content pre,.content code{{background:#f2efe8;border-radius:4px;padding:2px 5px;font-size:.88em;overflow:auto}}
.content pre{{padding:12px}} .content table{{border-collapse:collapse;max-width:100%;display:block;overflow:auto}}
.content td,.content th{{border:1px solid var(--line);padding:5px 8px}}
.attachments{{margin-top:16px;border-top:1px dashed var(--line);padding-top:10px}}
.attachments h3{{font-size:.82rem;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);margin:0 0 6px}}
.attachments ul{{margin:0;padding-left:20px}} .size{{color:var(--muted);font-size:.82rem}}
.edited{{color:var(--muted);font-size:.78rem;margin:10px 0 0}}
.signature{{margin-top:14px;border-top:1px solid var(--line);padding-top:8px;color:var(--muted);font-size:.85rem}}
.signature img{{max-width:100%;height:auto}} summary{{cursor:pointer}}
.threads{{width:100%;border-collapse:collapse;background:var(--panel);font-size:.92rem}}
.threads th,.threads td{{border-bottom:1px solid var(--line);padding:9px 10px;text-align:left;vertical-align:top}}
.threads th{{font-size:.74rem;letter-spacing:.06em;text-transform:uppercase;color:var(--muted)}}
.threads tr:hover{{background:#fbf9f5}} .num{{text-align:right;white-space:nowrap}}
.flag{{font-size:.66rem;text-transform:uppercase;letter-spacing:.05em;border:1px solid var(--line);
border-radius:3px;padding:1px 4px;color:var(--muted)}}
.filter{{width:100%;padding:10px 12px;border:1px solid var(--line);border-radius:6px;margin:14px 0 16px;
background:var(--panel);font:inherit}}
.forum-tree ul{{list-style:none;padding-left:22px;margin:4px 0}} .forum-tree>ul{{padding-left:0}}
.forum-tree li{{margin:3px 0}} .forum-tree .count{{color:var(--muted);font-size:.8rem}}
.forum-tree .depth-0>a{{font-weight:700}}
.warning{{background:#fff4d6;border:1px solid #e8d28a;padding:10px 14px;border-radius:6px}}
.poll{{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:16px 22px;margin-bottom:22px}}
footer{{margin-top:40px;border-top:1px solid var(--line);padding-top:16px;color:var(--muted);font-size:.82rem}}
@media (max-width:640px){{.wrap{{padding:18px 12px 50px}}h1{{font-size:1.55rem}}.post{{padding:15px}}
.threads th:nth-child(2),.threads td:nth-child(2),.threads th:nth-child(6),.threads td:nth-child(6){{display:none}}}}
</style></head>'''

    def write_indexes(self):
        if not self.forums:
            return
        for fid, forum in self.forums.items():
            target = self.forum_paths.get(fid) or self.forum_path(fid, forum['name'])
            self.forum_paths[fid] = target
            self.write_text_atomic(target, self.render_forum_index(forum))
        self.write_text_atomic(self.root / 'index.html', self.render_root())
        self.write_text_atomic(self.root / 'all-threads.html', self.render_all_threads())
        total_bytes = (self.fetcher.bytes if self.fetcher else 0) + self.loaded_bytes
        manifest = {
            'archive_type': 'vbulletin',
            'state_version': STATE_VERSION,
            'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'start_url': self.start_url,
            'site_title': self.site_title,
            'cancelled': self.cancel.is_set(),
            'forums': len(self.forums),
            'threads_discovered': len(self.threads),
            'threads_archived': len(self.archived),
            'posts': self.posts_count,
            'attachments': self.attachment_count,
            'media': self.media_count,
            'bytes': total_bytes,
            'errors_total': self.error_count,
            'media_errors': self.media_errors,
            'binary_disabled': self.binary_disabled,
            'errors': self.errors[-500:],
            'index': 'index.html',
            'all_threads': 'all-threads.html',
        }
        self.write_text_atomic(self.root / 'manifest.json',
                               json.dumps(manifest, indent=2, ensure_ascii=False))
        self.write_text_atomic(self.root / 'README.txt', self.readme_text(manifest))
        self.log(f'Wrote indexes and manifest ({len(self.archived)} threads, '
                 f'{self.posts_count} posts, {human_size(total_bytes)}).')
        return manifest

    def readme_text(self, manifest):
        return f'''{self.site_title} — offline archive
Generated: {manifest["generated_at"]}
Source: {self.start_url}

Open index.html to browse. all-threads.html lists every archived thread.
Threads are consolidated into one page per thread and include posts, quotes,
signatures, inline images, and downloaded attachments. Per-thread JSON lives
next to each HTML file. Attachments are in attachments/; external post images
are in media/.

This is a personal offline copy made with the member's own login. Links to
profiles, searches, private messages, and unarchived pages still point at the
live forum. If a file was skipped because of size/disk limits, its original
link is retained in the thread page.

Counts:
  forums:       {manifest["forums"]}
  threads:      {manifest["threads_archived"]} / {manifest["threads_discovered"]} discovered
  posts:        {manifest["posts"]}
  attachments:  {manifest["attachments"]}
  media files:  {manifest["media"]}
  bytes:        {human_size(manifest["bytes"])}
  errors:       {manifest["errors_total"]}
'''

    # -- top level ------------------------------------------------------

    def run(self):
        try:
            self.prepare()
            self.login()
            self.discover()
            self.archive()
            report = self.write_indexes()
            return report
        except (LoginError, KeyboardInterrupt):
            # Keep a usable partial archive and manifest when the session dies
            # or the user interrupts a long crawl.
            if self.forums:
                try:
                    self.write_indexes()
                except OSError:
                    pass
            raise
        except Cancelled:
            if self.forums:
                return self.write_indexes()
            raise
        finally:
            if self.fetcher:
                self.fetcher.close()


def build_parser():
    parser = argparse.ArgumentParser(
        description='Archive a vBulletin 4 forum with exported browser cookies.')
    parser.add_argument('--url', required=True, help='forum base URL, e.g. https://site/forum/')
    parser.add_argument('--cookies', help='cookies JSON/txt exported from a logged-in browser')
    parser.add_argument('--output', default='~/Downloads/VB-Archive', help='archive destination')
    parser.add_argument('--delay', type=float, default=0.25, help='seconds between requests')
    parser.add_argument('--limit', type=int, default=0, help='archive only the first N threads (0 = all)')
    parser.add_argument('--forums', default='', help='comma-separated forum IDs to archive')
    parser.add_argument('--no-attachments', action='store_true')
    parser.add_argument('--no-images', action='store_true', help='do not download external post images')
    parser.add_argument('--raw', action='store_true', help='also keep original thread page HTML')
    parser.add_argument('--no-resume', action='store_true')
    parser.add_argument('--max-attachment-mb', type=int, default=100)
    parser.add_argument('--max-total-gb', type=float, default=0.0)
    parser.add_argument('--reserve-gb', type=float, default=1.0)
    parser.add_argument('--list-forums', action='store_true', help='discover and print forums, then exit')
    parser.add_argument('--quiet', action='store_true')
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    forum_ids = tuple(int(value) for value in args.forums.split(',') if value.strip().isdigit())
    options = ForumOptions(
        url=args.url,
        output=Path(args.output),
        cookies=Path(args.cookies) if args.cookies else None,
        delay=args.delay,
        thread_limit=args.limit,
        forum_ids=forum_ids,
        include_attachments=not args.no_attachments,
        download_images=not args.no_images,
        external_images=not args.no_images,
        max_attachment_mb=args.max_attachment_mb,
        max_total_gb=args.max_total_gb,
        reserve_gb=args.reserve_gb,
        keep_raw=args.raw,
        resume=not args.no_resume,
    )
    cancel = threading.Event()
    last_stats = [0.0]

    def on_event(kind, payload):
        if kind == 'log':
            if not args.quiet:
                print(payload, flush=True)
        elif kind == 'stats':
            now = time.monotonic()
            if now - last_stats[0] >= 15:
                last_stats[0] = now
                print(f'  [{payload.get("phase", "")}] threads {payload.get("threads", 0)}/'
                      f'{payload.get("threads_total", 0)} · posts {payload.get("posts", 0)} · '
                      f'attachments {payload.get("attachments", 0)} · '
                      f'{human_size(payload.get("bytes", 0))} · errors {payload.get("errors", 0)}',
                      flush=True)

    archive = ForumArchive(options, event=on_event, cancel=cancel)
    try:
        if args.list_forums:
            archive.prepare()
            archive.login()
            archive.discover()
            for fid, forum in sorted(archive.forums.items()):
                print(f'{fid:4} {forum["thread_total"]:6} threads  {forum["name"]}')
            return 0
        report = archive.run()
    except KeyboardInterrupt:
        cancel.set()
        print('\nInterrupted. Progress is saved; run the same command to resume.', file=sys.stderr)
        return 130
    except (ArchiveError, ValueError, OSError) as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 1
    print(json.dumps({key: report.get(key) for key in (
        'threads_archived', 'threads_discovered', 'posts', 'attachments', 'media',
        'bytes', 'errors_total', 'binary_disabled')}, indent=2))
    print(f'Archive: {archive.root}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
