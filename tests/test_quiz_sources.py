import ssl
import threading
import unittest
from dataclasses import replace
from unittest.mock import patch

import quiz_sources as sources


class Response:
    def __init__(self, body="", status=200, location=None, content_type="text/html", length=None):
        self.body = body.encode()
        self.status = status
        self.headers = {"Location": location} if location else {}
        self.content_type = content_type
        self.content_length = length
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def iter_chunked(self, size):
        for i in range(0, len(self.body), size):
            yield self.body[i:i+size]


class Session:
    def __init__(self, routes):
        self.routes = routes
        self.requested = []

    def get(self, url, *, ssl, timeout, allow_redirects):
        assert ssl.check_hostname and ssl.verify_mode == 2
        assert not allow_redirects and 0 < timeout.total <= 10
        self.requested.append(url)
        result = self.routes[url]
        if isinstance(result, Exception):
            raise result
        return result


GAMES = sources._SOURCES["games"]
BASE = "https://factorio.com"
INDEX = BASE + "/blog/"
ONE = BASE + "/blog/post/fff-1"
TWO = BASE + "/blog/post/fff-2"
THREE = BASE + "/blog/post/fff-3"
PARAGRAPH = "In this release, a new machine recycles components on the space platform. " * 5


def listing(*urls):
    return Response("".join(f'<a href="{url}">Article</a>' for url in urls))


def article():
    return Response(f"""<title>Page title | Publisher</title><h1>A real <i>headline</i></h1>
        <div class="panel-inset-lighter"><p>{PARAGRAPH}
        <script>script data</script><!-- hidden comment --></p>
        <section id="comments"><p>{'visitor text ' * 60}</p></section>
        <p hidden>hidden data</p></div><h1>Cookie preferences</h1>
        <footer><p>footer text</p></footer>""")


class QuizSourcesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cache = patch.object(sources, "_index_cache", {})
        self.cache.start()
        self.addCleanup(self.cache.stop)

    def test_only_specific_https_publisher_article_paths(self):
        for raw in (
            "http://factorio.com/blog/post/fff-1", "//other.example/blog/post/fff-1",
            "https://factorio.com@other.example/blog/post/fff-1",
            "https://user@factorio.com/blog/post/fff-1", "https://factorio.com:443/blog/post/fff-1",
            "/forums/post/fff-1", "/blog/post/%2e%2e/fff-1", "/blog/../blog/post/fff-1",
            "/blog/post/fff-1?next=https://other.example/", "/blog/post/fff-1#comment-2",
        ):
            with self.subTest(raw=raw):
                self.assertIsNone(sources._article_url(GAMES, INDEX, raw))
        self.assertEqual(sources._article_url(GAMES, INDEX, "/blog/post/fff-1"), ONE)
        self.assertEqual(sources._TLS.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(sources._TLS.check_hostname)

    async def test_unavailable_first_article_redirect_filter_and_clean_body(self):
        session = Session({INDEX: listing(ONE, TWO, THREE, "https://other.example/"),
                           ONE: TimeoutError(),
                           TWO: Response(status=302, location="https://other.example/blog/post/fff-1"),
                           THREE: article()})
        doc, _ = await sources.next_document(session, "games", None, ())
        self.assertEqual((doc.url, doc.title, doc.text), (THREE, "A real headline", PARAGRAPH.strip()))
        self.assertEqual(session.requested, [INDEX, ONE, TWO, THREE])

    async def test_safe_canonical_redirect_and_seen_final_url(self):
        session = Session({INDEX: listing(ONE, THREE), ONE: Response(status=301, location=TWO), TWO: article(),
                           THREE: article()})
        doc, _ = await sources.next_document(session, "games", None, (TWO,))
        self.assertEqual(doc.url, THREE)
        self.assertIn(TWO, session.requested)

    async def test_resume_revalidates_saved_url_before_request(self):
        session = Session({ONE: Response(status=302, location=TWO), TWO: article()})
        for unsafe in ("//other.example/", "/blog/post/fff-1", ONE + "?key=x", "https://other.example/" + ONE):
            self.assertIsNone(await sources.read_document(session, "games", unsafe))
        self.assertEqual(session.requested, [])
        self.assertEqual((await sources.read_document(session, "games", ONE)).url, TWO)

    async def test_seen_seed_alias_archive_and_future_headline(self):
        archive = BASE + "/blog/2"
        session = Session({INDEX: listing(ONE), archive: listing(TWO), TWO: article(), THREE: article()})
        seed = "https://www.factorio.com/blog/post/fff-1/?utm_medium=seed#part"
        doc, cursor = await sources.next_document(session, "games", None, (seed,))
        self.assertEqual(doc.url, TWO)
        sources._index_cache.clear()
        session.routes[INDEX] = listing(THREE, ONE)
        doc, _ = await sources.next_document(session, "games", cursor, (seed, TWO))
        self.assertEqual(doc.url, THREE)

    async def test_attempt_limit_moves_past_bad_candidates(self):
        urls = [f"{BASE}/blog/post/fff-{i}" for i in range(1, 5)]
        session = Session({INDEX: listing(*urls), **{u: Response(status=404) for u in urls}})
        session.routes[urls[-1]] = article()
        doc, cursor = await sources.next_document(session, "games", None, ())
        self.assertIsNone(doc)
        self.assertEqual(len(session.requested), 4)
        doc, _ = await sources.next_document(session, "games", cursor, ())
        self.assertEqual(doc.url, urls[-1])

    async def test_failed_index_preserves_cursor(self):
        session = Session({INDEX: Response(status=503)})
        self.assertEqual(await sources.next_document(session, "games", None, ()), (None, None))
        self.assertEqual(await sources.next_document(session, "games", "saved", ()), (None, "saved"))

    async def test_retired_archive_advances_but_temporary_error_retries(self):
        source = sources._SOURCES["culture"]
        base = f"https://{source.host}"
        fresh, retired, older = [base + path for path in source.indexes]
        known, new = [f"{base}/folklife/2026/12/story-{i}/" for i in (1, 2)]
        body = Response(f'<title>Older story</title><article class="entry-content"><p>{PARAGRAPH}</p></article>')
        older_index = Response(f"<urlset><url><loc>{new}</loc></url></urlset>", content_type="text/xml")
        for status in (404, 410, 429, 503):
            with self.subTest(status=status):
                sources._index_cache.clear()
                session = Session({fresh: listing(known), retired: Response(status=status),
                                   older: older_index, new: body})
                doc, cursor = await sources.next_document(session, "culture", None, (known,))
                self.assertIsNone(doc)
                if status in (429, 503):
                    self.assertTrue(cursor.startswith("1|"))
                    doc, retry_cursor = await sources.next_document(session, "culture", cursor, (known,))
                    self.assertEqual((doc, retry_cursor), (None, cursor))
                    self.assertNotIn(older, session.requested)
                else:
                    doc, _ = await sources.next_document(session, "culture", cursor, (known,))
                    self.assertEqual(doc.url, new)

    async def test_retired_front_page_still_allows_archive_discovery(self):
        archive = BASE + "/blog/2"
        session = Session({INDEX: Response(status=410), archive: listing(TWO), TWO: article()})
        doc, _ = await sources.next_document(session, "games", None, ())
        self.assertEqual(doc.url, TWO)

    async def test_article_skipped_on_timeout_is_retried_after_wraparound(self):
        archive = BASE + "/blog/2"
        source = replace(GAMES, indexes=("/blog/", "/blog/2"))
        with patch.dict(sources._SOURCES, games=source):
            session = Session({INDEX: listing(ONE), archive: listing(TWO), ONE: TimeoutError(), TWO: article()})
            doc, cursor = await sources.next_document(session, "games", None, ())
            self.assertEqual(doc.url, TWO)
            session.routes[ONE] = article()
            doc, cursor = await sources.next_document(session, "games", cursor, (TWO,))
            self.assertIsNone(doc)
            doc, _ = await sources.next_document(session, "games", cursor, (TWO,))
            self.assertEqual(doc.url, ONE)

    async def test_parsing_runs_outside_discord_event_loop(self):
        loop_thread = threading.get_ident()
        def guarded(parser):
            def wrapper(*args):
                self.assertNotEqual(threading.get_ident(), loop_thread)
                return parser(*args)
            return wrapper
        session = Session({INDEX: listing(ONE), ONE: article()})
        with patch.object(sources, "_parse_index", guarded(sources._parse_index)), \
                patch.object(sources, "_parse_article", guarded(sources._parse_article)):
            doc, _ = await sources.next_document(session, "games", None, ())
        self.assertEqual(doc.url, ONE)

    async def test_limits_for_redirects_and_body_with_no_content_length(self):
        session = Session({ONE: Response(status=302, location=ONE)})
        self.assertIsNone(await sources._fetch(session, ONE, max_bytes=1024, allowed_redirect=lambda _: True))
        self.assertEqual(len(session.requested), 3)
        session = Session({ONE: Response("x" * 32769)})
        self.assertIsNone(await sources._fetch(session, ONE, max_bytes=32768, allowed_redirect=lambda _: True))
        session = Session({ONE: Response(content_type="application/octet-stream")})
        self.assertIsNone(await sources._fetch(session, ONE, max_bytes=1024, allowed_redirect=lambda _: True))

    async def test_xml_indexes_only_use_publisher_loc_and_reject_dtd(self):
        source = sources._SOURCES["lol"]
        index = f"https://{source.host}{source.indexes[1]}"
        url = f"https://{source.host}/en-us/news/dev/dev-mel/"
        session = Session({index: Response(f"""<urlset xmlns="https://example.com/sitemap">
            <url><loc>{url}</loc><image><loc>https://visitor.example/click</loc></image></url>
            <url><loc>https://visitor.example/test</loc></url></urlset>""", content_type="text/xml")})
        self.assertEqual(await sources._index(session, source, 1), (url,))
        sources._index_cache.clear()
        session.routes[index] = Response('<!DOCTYPE urlset [<!ENTITY x "abc">]><urlset/>', content_type="text/xml")
        self.assertIsNone(await sources._index(session, source, 1))

    def test_each_publisher_uses_an_editorial_body(self):
        for topic, source in sources._SOURCES.items():
            with self.subTest(topic=topic):
                outside = "Outside the article. " * 30
                page = sources._Page(source, "https://example.com/")
                page.feed(f'<title>Title</title><p>{outside}</p><div class="{source.body_class}"><p>{PARAGRAPH}</p></div>')
                self.assertEqual(page.document().text, PARAGRAPH.strip())

    def test_wube_page_title_excludes_site_suffix(self):
        page = sources._Page(GAMES, ONE)
        page.feed(f'<title>Friday Facts #449 - 2.1 Stable | Factorio</title><div class="panel-inset-lighter"><p>{PARAGRAPH}</p></div>')
        self.assertEqual(page.document().title, "Friday Facts #449 - 2.1 Stable")
