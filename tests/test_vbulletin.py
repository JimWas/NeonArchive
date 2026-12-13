import json
import tempfile
import unittest
from pathlib import Path

from bs4 import BeautifulSoup

from vbulletin import (
    ForumArchive, ForumOptions, Resource, extract_attachment_id,
    extract_forum_id, extract_thread_id, load_cookie_jar, safe_slug, scrub_url,
)

ROOT = '''<!doctype html><html><head><title>Test Forum</title></head><body>
<div id="toplinks"><ul class="isuser">
<li><a href="login.php?do=logout&amp;logouthash=x">Log Out</a></li>
<li class="welcomelink">Welcome, <a href="member.php?1-tester">tester</a></li>
</ul></div>
<a href="forumdisplay.php?9-Test-Forum">Test Forum</a>
<a href="forumdisplay.php?do=markread&amp;markreadhash=x">Mark read</a>
</body></html>'''

FORUM = '''<!doctype html><html><head><title>Test Forum</title></head><body>
<div id="breadcrumb"><ul>
<li class="navbithome"><a href="index.php">Home</a></li>
<li class="navbit"><a href="forum.php">Forum</a></li>
<li class="navbit"><a href="forumdisplay.php?8-Category">Category</a></li>
<li class="navbit lastnavbit"><span>Test Forum</span></li>
</ul></div>
<p class="forumdescription">A test forum</p>
<form action="forumdisplay.php?9-Test-Forum" method="get" class="pagination">
<span><a class="popupctrl" href="javascript://">Page 1 of 1</a></span></form>
<span>Threads 1 to 1 of 1</span>
<ol id="threads" class="threads">
<li class="threadbit attachments" id="thread_100">
<h3 class="threadtitle"><a class="title" href="showthread.php?100-Hello">Hello</a></h3>
<div class="threadmeta"><div class="author"><a class="username" href="member.php?1-tester">tester</a></div></div>
<ul class="threadstats"><li>Replies: 2</li><li>Views: 10</li></ul>
<dl class="threadlastpost"><dd>01-02-2024, 03:00 PM
<a class="lastpostdate" href="showthread.php?100-Hello&amp;p=1003#post1003">Go</a></dd></dl>
</li></ol></body></html>'''

THREAD1 = '''<!doctype html><html><head><title>Hello - Page 1</title></head><body>
<div id="toplinks"><ul><li><a href="login.php?do=logout&amp;logouthash=x">Log Out</a></li></ul></div>
<div id="breadcrumb"><ul>
<li class="navbit"><a href="forum.php">Forum</a></li>
<li class="navbit"><a href="forumdisplay.php?8-Category">Category</a></li>
<li class="navbit"><a href="forumdisplay.php?9-Test-Forum">Test Forum</a></li>
</ul></div>
<h1>Thread: <span class="threadtitle"><a href="showthread.php?100-Hello">Hello</a></span></h1>
<form class="pagination"><span><a class="popupctrl">Page 1 of 2</a></span>
<a rel="next" href="showthread.php?100-Hello/page2">2</a></form>
<div class="postpagestats">Results 1 to 2 of 3</div>
<ol class="posts">
<li class="postbitlegacy postcontainer" id="post_1001">
<div class="posthead"><span class="postdate"><span class="date">01-01-2024, 10:00 AM</span></span>
<a class="postcounter" href="#post1001">#1</a></div>
<div class="postdetails"><div class="userinfo">
<a class="username" href="member.php?1-tester">tester</a><span class="usertitle">Member</span>
<dl class="userinfo_extra"><dt>Join Date</dt><dd>Jan 2024</dd></dl></div>
<div class="postbody"><div class="postrow"><h2 class="title icon">Hello</h2>
<div class="content"><div id="post_message_1001"><blockquote class="postcontent restore">
Hi there <script>alert(1)</script>
<a href="attachment.php?attachmentid=1&amp;d=1" id="attachment1"><img class="thumbnail"
src="attachment.php?attachmentid=1&amp;d=1&amp;thumb=1" alt="Name: pic.jpg"></a>
<a href="showthread.php?100-Hello">same thread</a>
</blockquote></div></div></div></div></li>
<li class="postbitlegacy postcontainer" id="post_1002">
<div class="posthead"><span class="postdate"><span class="date">01-01-2024, 11:00 AM</span></span>
<a class="postcounter">#2</a></div>
<div class="postdetails"><div class="userinfo"><a class="username" href="member.php?2-other">other</a></div>
<div class="postbody"><div class="postrow"><div class="content"><div id="post_message_1002">
<p>Photo: <img src="https://img.test/a.jpg" alt="photo"></p>
<p><a href="javascript:alert(2)">bad</a> <a href="https://example.com/page">external</a></p>
<p><a href="data:text/html,bad">data</a> <a href="showthread.php?100-Hello&amp;securitytoken=secret">token</a></p>
</div></div></div></div></li>
</ol></body></html>'''

THREAD2 = '''<!doctype html><html><head><title>Hello - Page 2</title></head><body>
<div id="toplinks"><ul><li><a href="login.php?do=logout&amp;logouthash=x">Log Out</a></li></ul></div>
<div id="breadcrumb"><ul><li class="navbit"><a href="forumdisplay.php?9-Test-Forum">Test Forum</a></li></ul></div>
<form class="pagination"><span>Page 2 of 2</span></form>
<div class="postpagestats">Results 3 to 3 of 3</div>
<ol class="posts"><li class="postbitlegacy postcontainer" id="post_1003">
<div class="posthead"><span class="postdate"><span class="date">01-02-2024, 03:00 PM</span></span>
<a class="postcounter">#3</a></div>
<div class="postdetails"><div class="userinfo"><a class="username" href="member.php?1-tester">tester</a></div>
<div class="postbody"><div class="postrow"><div class="content"><div id="post_message_1003">
<p>Final post with a <a href="showthread.php?101-Other">link to another thread</a>.</p>
</div></div></div></div></li></ol></body></html>'''


class FakeFetcher:
    def __init__(self, routes):
        self.routes = routes
        self.bytes = 0
        self.requests = 0
        self.cookies_loaded = 0

    def get(self, url, *, limit, kind='page', referer=None, same_host=True, deadline=None,
            retries=None, timeout=None):
        self.requests += 1
        route = self.routes.get(url)
        if route is None:
            from vbulletin import FetchError
            raise FetchError(f'no fixture for {url}', url=url)
        content_type, body, headers = route
        if isinstance(body, str):
            body = body.encode('utf-8')
        self.bytes += len(body)
        return Resource(url=url, final_url=url, status=200, headers=headers or
                        {'Content-Type': content_type}, body=body,
                        content_type=content_type.split(';')[0].strip().lower())

    def close(self):
        pass


class TestArchive(ForumArchive):
    def __init__(self, *args, routes=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.routes = routes or {}

    def prepare(self):
        super().prepare()
        self.fetcher.close()
        self.fetcher = FakeFetcher(self.routes)


def make_routes():
    return {
        'http://test/forum/forum.php': ('text/html', ROOT, None),
        'http://test/forum/forumdisplay.php?9-x': ('text/html', FORUM, None),
        'http://test/forum/showthread.php?100-x': ('text/html', THREAD1, None),
        'http://test/forum/showthread.php?100-x/page2': ('text/html', THREAD2, None),
        'http://test/forum/attachment.php?attachmentid=1&d=1': (
            'image/jpeg', b'\xff\xd8\xff\xe0fixture',
            {'Content-Type': 'image/jpeg',
             'Content-Disposition': 'attachment; filename="pic.jpg"'}),
        'https://img.test/a.jpg': ('image/jpeg', b'\xff\xd8\xff\xe0media',
                                   {'Content-Type': 'image/jpeg'}),
    }


class CookieTest(unittest.TestCase):
    def test_filters_and_scopes_cookies(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'cookies.json'
            path.write_text(json.dumps([
                {'domain': '.bb8builders.club', 'name': 'bb_userid', 'value': '42',
                 'path': '/', 'secure': True, 'httpOnly': True},
                {'domain': 'bb8builders.club', 'name': 'session', 'value': 'abc',
                 'path': '/', 'expirationDate': 4102444800},
                {'domain': '.evil.example', 'name': 'other', 'value': 'nope'},
            ]))
            jar, count = load_cookie_jar(path, 'bb8builders.club')
            self.assertEqual(count, 2)
            self.assertTrue(any(cookie.name == 'bb_userid' and cookie.value == '42'
                                for cookie in jar))
            import requests
            session = requests.Session()
            session.cookies = jar
            request = session.prepare_request(requests.Request('GET', 'https://i.imgur.com/x.jpg'))
            self.assertIsNone(request.headers.get('Cookie'))


class ParserTest(unittest.TestCase):
    def test_identifiers_and_slugs(self):
        self.assertEqual(extract_forum_id('forumdisplay.php?9-Build-Logs'), 9)
        self.assertEqual(extract_forum_id('forumdisplay.php?f=12'), 12)
        self.assertEqual(extract_thread_id('showthread.php?3512-title'), 3512)
        self.assertEqual(extract_thread_id('showthread.php?t=3512&page=2'), 3512)
        self.assertEqual(extract_attachment_id('attachment.php?attachmentid=42&d=1'), 42)
        self.assertEqual(safe_slug('Français / French'), 'francais-french')
        self.assertEqual(scrub_url('https://x/forum/showthread.php?t=1&s=abc&securitytoken=def'),
                         'https://x/forum/showthread.php?t=1')

    def test_thread_list_parsing(self):
        with tempfile.TemporaryDirectory() as temp:
            archive = TestArchive(
                ForumOptions(url='http://test/forum/', output=Path(temp), delay=0),
                routes=make_routes())
            soup = BeautifulSoup(FORUM, 'html.parser')
            info = archive.parse_forum_page(soup, 9)
            self.assertEqual(info['name'], 'Test Forum')
            self.assertEqual(info['parent_id'], 8)
            self.assertEqual(info['thread_total'], 1)
            threads = archive.parse_thread_list(soup)
            self.assertEqual(len(threads), 1)
            self.assertEqual(threads[0]['thread_id'], 100)
            self.assertEqual(threads[0]['author'], 'tester')
            self.assertTrue(threads[0]['has_attachments'])
            self.assertEqual(threads[0]['last_post'], '01-02-2024, 03:00 PM')


class ArchiveIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / 'archive'
        self.events = []

    def tearDown(self):
        self.temp.cleanup()

    def run_archive(self, routes=None):
        archive = TestArchive(
            ForumOptions(url='http://test/forum/', output=self.root, delay=0,
                         cookies=None, resume=True),
            event=lambda kind, payload: self.events.append((kind, payload)),
            routes=routes or make_routes())
        return archive, archive.run()

    def test_full_archive_and_resume(self):
        archive, report = self.run_archive()
        self.assertEqual(report['threads_archived'], 1)
        self.assertEqual(report['posts'], 3)
        self.assertEqual(report['attachments'], 1)
        self.assertEqual(report['media'], 1)
        self.assertTrue((self.root / 'index.html').exists())
        self.assertTrue((self.root / 'all-threads.html').exists())
        self.assertTrue((self.root / 'forums' / '9-test-forum.html').exists())
        thread_dir = self.root / 'threads' / '9'
        pages = list(thread_dir.glob('*.html'))
        self.assertEqual(len(pages), 1)
        page = pages[0]
        soup = BeautifulSoup(page.read_text(), 'html.parser')
        self.assertEqual(len(soup.select('article.post')), 3)
        self.assertFalse(soup.find('script'))
        self.assertNotIn('javascript:', str(soup))
        self.assertIsNone(soup.find('a', href=lambda value: value and value.startswith('data:')))
        self.assertNotIn('securitytoken', str(soup))
        for image in soup.select('.content img'):
            if not str(image.get('src', '')).startswith('data:'):
                self.assertTrue((page.parent / image['src']).resolve().exists(), image['src'])
        self.assertTrue(list((self.root / 'attachments').glob('1-*.jpg')))
        self.assertTrue(list((self.root / 'media').glob('*.jpg')))
        self.assertIsNone(soup.find('a', href='javascript:alert(2)'))
        data = json.loads(next(thread_dir.glob('*.json')).read_text())
        self.assertEqual(len(data['posts']), 3)
        self.assertEqual(data['pages'], 2)
        self.assertEqual(data['posts'][0]['attachments'][0]['filename'], 'pic.jpg')
        self.assertIn('same thread', soup.get_text())

        # A second run must reuse completed threads and attachments.
        archive2, report2 = self.run_archive()
        self.assertEqual(report2['threads_archived'], 1)
        self.assertTrue(any('already archived' in payload for kind, payload in self.events if kind == 'log'))
        self.assertFalse(any(kind == 'stats' and payload.get('errors') for kind, payload in self.events))


if __name__ == '__main__':
    unittest.main()
