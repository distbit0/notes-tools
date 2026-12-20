import datetime
import json
import threading
from pathlib import Path

import pytest
import requests

import blog_import as bi


def make_config(tmp_path: Path, text: str) -> bi.Config:
    blogs_file = tmp_path / "blogs.md"
    blogs_file.write_text(text)
    return bi.Config(
        blogs_file=blogs_file,
        skip_sections=frozenset({"for dad"}),
        state_dir=tmp_path / "state",
        redirect_uri="http://127.0.0.1:8735/inoreader-callback",
        zone2_reserve=10,
        transient_failure_days=3,
        folder="To sort",
    )


class StubClient:
    def __init__(self, subscriptions: list[bi.Subscription], writes: int = 100, limit_after: int | None = None):
        self._subscriptions = subscriptions
        self.writes = writes
        self.limit_after = limit_after  # Inoreader refuses writes after this many (another app used the quota)
        self.subscribed: list[str] = []

    def subscriptions(self) -> list[bi.Subscription]:
        return self._subscriptions

    def writes_left(self) -> int:
        return self.writes - len(self.subscribed)

    def subscribe(self, feed_url: str) -> bool:
        if self.limit_after is not None and len(self.subscribed) >= self.limit_after:
            raise bi.DailyLimitError("Inoreader's daily API limit is reached")
        self.subscribed.append(feed_url)
        return True

    def add_to_folder(self, stream_id: str) -> bool:
        self.subscribed.append(stream_id)
        return True


def stub_discover(results: dict[str, bi.Discovery]):
    return lambda session, url, web=None: results[url]


class StubWeb:
    def __init__(self, error: bi.WebFeedError | None = None):
        self.error = error
        self.created: list[str] = []

    def create_web_feed(self, url: str) -> bi.WebFeed:
        if self.error:
            raise self.error
        self.created.append(url)
        return bi.WebFeed(page_url=url, title="Site", first_posts=("One", "Two", "Three"))


def test_parse_entries_skips_frontmatter_headings_annotations_and_skipped_sections():
    text = "\n".join([
        "---",
        "gist_url: https://gist.github.com/abc",
        "---",
        "look at blogs of: https://i.imgur.com/x.png",
        "",
        "https://kunnas.com ",
        "desmolysium.substack.com",
        "- https://listed.example.com/",
        "https://old.example.com/ [not imported: no feed]",
        "for dad",
        "https://www.youtube.com/@MoneroTalk",
    ])
    entries = bi.parse_entries(text, frozenset({"for dad"}))
    assert [(entry.raw, entry.url) for entry in entries] == [
        ("look at blogs of: https://i.imgur.com/x.png", None),
        ("https://kunnas.com ", "https://kunnas.com"),
        ("desmolysium.substack.com", "https://desmolysium.substack.com"),
        ("- https://listed.example.com/", "https://listed.example.com/"),
    ]


def test_apply_file_changes_matches_lines_by_text_and_keeps_other_edits(tmp_path):
    path = tmp_path / "blogs.md"
    path.write_text("https://a.example/\nhttps://b.example/\nhttps://a.example/\nnew line added meanwhile\nhttps://c.example/\n")
    bi.apply_file_changes(path, ["https://a.example/", "https://a.example/", "https://gone.example/"], {"https://c.example/": "no feed"})
    assert path.read_text() == "https://b.example/\nnew line added meanwhile\nhttps://c.example/ [not imported: no feed]\n"


def test_followed_sites_tells_apart_blogs_on_shared_hosts():
    followed = bi.FollowedSites([
        bi.Subscription("https://api.paragraph.com/blogs/rss/@ngi", "https://paragraph.com/@ngi", "NGI"),
        bi.Subscription("https://www.youtube.com/feeds/videos.xml?channel_id=UC6rwMM9OfGZtliD2dARqiSw", "https://www.youtube.com/channel/UC6rwMM9OfGZtliD2dARqiSw", "Devinterp"),
        bi.Subscription("https://feeds.feedburner.com/SomeBlog", "https://someblog.example/", "Some Blog"),
        bi.Subscription("https://www.example.org/feed/", "https://example.org/", "Example"),
    ])
    assert followed.match_site("https://paragraph.com/@ngi") == "NGI"
    assert followed.match_site("https://paragraph.com/@other") is None
    assert followed.match_site("https://feeds.feedburner.com/OtherBlog") is None
    assert followed.match_site("https://yewtu.be/channel/UC6rwMM9OfGZtliD2dARqiSw") is None  # matched by its feed instead
    assert followed.match_feed("https://www.youtube.com/feeds/videos.xml?channel_id=UC6rwMM9OfGZtliD2dARqiSw") == "Devinterp"
    assert followed.match_site("http://example.org/blog/") == "Example"
    assert followed.match_feed("http://example.org/feed") == "Example"
    assert followed.match_feed("https://example.org//feed/") == "Example"


def test_webfeed_subscriptions_are_recognised_by_their_page():
    subscription = bi.subscription_from_api({
        "id": "feed/webfeed://https%3A%2F%2Fwww.paradigm.xyz%2Fwriting--0cf4fc62",
        "url": "webfeed://https%3A%2F%2Fwww.paradigm.xyz%2Fwriting--0cf4fc62",
        "htmlUrl": "https://www.paradigm.xyz/writing",
        "title": "Writing - Paradigm",
    })
    assert bi.FollowedSites([subscription]).match_site("https://paradigm.xyz/") == "Writing - Paradigm"


def test_run_subscribes_new_feeds_removes_followed_and_annotates_failures(tmp_path):
    config = make_config(tmp_path, "\n".join([
        "https://followed.example/archive",
        "https://new.example/",
        "https://new.example/",
        "https://nofeed.example/",
        "blogs mentioned here: https://list.example/",
        "",
    ]))
    client = StubClient([bi.Subscription("https://followed.example/feed", "https://followed.example/", "Followed")])
    discover = stub_discover({
        "https://new.example/": bi.Discovery(feed_url="https://new.example/feed", page_url="https://new.example/"),
        "https://nofeed.example/": bi.Discovery(page_url="https://nofeed.example/", reason="the page no longer exists (HTTP 404)"),
    })
    report = bi.run(config, client, dry_run=False, discover=discover)
    assert client.subscribed == ["https://new.example/feed"]
    assert [raw for raw, _ in report.already_followed] == ["https://followed.example/archive", "https://new.example/"]
    assert config.blogs_file.read_text() == "\n".join([
        "https://nofeed.example/ [not imported: the page no longer exists (HTTP 404)]",
        f"blogs mentioned here: https://list.example/ [not imported: {bi.NEEDS_EXPANDING_REASON}]",
        "",
    ])


def test_transient_failures_wait_before_being_annotated(tmp_path):
    config = make_config(tmp_path, "https://flaky.example/\n")
    discover = stub_discover({"https://flaky.example/": bi.Discovery(reason="could not load the page", transient=True)})
    day_one = datetime.date(2026, 12, 10)
    report = bi.run(config, StubClient([]), dry_run=False, discover=discover, today=day_one)
    assert len(report.waiting) == 1 and config.blogs_file.read_text() == "https://flaky.example/\n"
    bi.run(config, StubClient([]), dry_run=False, discover=discover, today=day_one + datetime.timedelta(days=2))
    assert config.blogs_file.read_text() == "https://flaky.example/\n"
    report = bi.run(config, StubClient([]), dry_run=False, discover=discover, today=day_one + datetime.timedelta(days=3))
    assert config.blogs_file.read_text() == "https://flaky.example/ [not imported: could not load the page, since 2026-12-10]\n"


def test_write_limit_leaves_remaining_lines_for_a_later_run(tmp_path):
    config = make_config(tmp_path, "https://one.example/\nhttps://two.example/\n")
    discover = stub_discover({
        url: bi.Discovery(feed_url=f"{url}feed", page_url=url) for url in ("https://one.example/", "https://two.example/")
    })
    client = StubClient([], writes=1)
    report = bi.run(config, client, dry_run=False, discover=discover)
    assert client.subscribed == ["https://one.example/feed"]
    assert len(report.waiting) == 1
    assert config.blogs_file.read_text() == "https://two.example/\n"


def test_dry_run_changes_nothing(tmp_path):
    config = make_config(tmp_path, "https://one.example/\n")
    client = StubClient([])
    bi.run(config, client, dry_run=True, discover=stub_discover({"https://one.example/": bi.Discovery(feed_url="https://one.example/feed")}))
    assert client.subscribed == []
    assert config.blogs_file.read_text() == "https://one.example/\n"
    assert not (config.state_dir / "transient-failures.json").exists()


def test_feed_links_prefer_the_listed_pages_own_feed():
    html = """<html><head>
    <link rel="alternate" type="application/rss+xml" title="Blog" href="/feed/">
    <link rel="alternate" type="application/rss+xml" title="Blog &raquo; Comments Feed" href="/comments/feed/">
    <link rel="alternate" type="application/rss+xml" title="Essays" href="/category/essays/feed/">
    <link rel="alternate" type="application/json" href="/wp-json/wp/v2/categories/3">
    </head></html>"""
    page = "https://blog.example/category/essays/"
    links = bi.feed_links(html, page)
    assert links == ["https://blog.example/feed/", "https://blog.example/category/essays/feed/"]
    assert bi.preferred_order(links, page)[0] == "https://blog.example/category/essays/feed/"


def test_feedless_sites_get_a_web_feed_only_when_the_web_app_is_available(tmp_path):
    feedless = {"https://plain.example/": bi.Discovery(page_url="https://plain.example/", reason="no RSS or Atom feed found", feedless=True)}
    config = make_config(tmp_path, "https://plain.example/\n")
    report = bi.run(config, StubClient([]), dry_run=False, web=None, web_problem="Brave is signed out", discover=stub_discover(feedless))
    assert report.waiting and config.blogs_file.read_text() == "https://plain.example/\n"

    web = StubWeb()
    report = bi.run(config, StubClient([]), dry_run=False, web=web, discover=stub_discover(feedless))
    assert web.created == ["https://plain.example/"]
    assert "web feed" in report.subscribed[0][1]
    assert config.blogs_file.read_text() == ""


def test_a_page_without_a_post_list_is_annotated(tmp_path):
    feedless = {"https://plain.example/": bi.Discovery(page_url="https://plain.example/", reason="no RSS or Atom feed found", feedless=True)}
    config = make_config(tmp_path, "https://plain.example/\n")
    web = StubWeb(bi.WebFeedError("Inoreader's web feed builder found no list of posts on the page", transient=False))
    bi.run(config, StubClient([]), dry_run=False, web=web, discover=stub_discover(feedless))
    assert config.blogs_file.read_text() == "https://plain.example/ [not imported: no RSS or Atom feed found, and Inoreader's web feed builder found no list of posts on the page]\n"


def test_inoreader_search_results_are_parsed_from_follow_buttons():
    html = """<button class="btn follow-button" onclick="add_subscription('https:\\/\\/www.goodthoughts.blog\\/feed',true,true,this)">Follow</button>
    <button onclick="dialog('page2rss_dialog', { url : 'https:\\/\\/www.goodthoughts.blog\\/' });">Create Web feed</button>"""
    matches = bi.INOREADER_SEARCH_FEED.findall(html)
    assert [match.replace("\\/", "/") for match in matches] == ["https://www.goodthoughts.blog/feed"]


def test_daily_limit_midway_keeps_file_edits(tmp_path):
    """Inoreader refusing writes partway (its quota is shared) must not lose the lines already handled."""
    config = make_config(tmp_path, "https://a.example/\nhttps://b.example/\nhttps://c.example/\n")
    discoveries = {url: bi.Discovery(feed_url=url + "feed", page_url=url) for url in ("https://a.example/", "https://b.example/", "https://c.example/")}
    client = StubClient([], limit_after=1)
    report = bi.run(config, client, dry_run=False, discover=stub_discover(discoveries))
    assert client.subscribed == ["https://a.example/feed"]
    assert config.blogs_file.read_text() == "https://b.example/\nhttps://c.example/\n"
    assert [raw for raw, _ in report.waiting] == ["https://b.example/", "https://c.example/"]


def test_substack_custom_domain_followed_under_its_substack_address(tmp_path):
    config = make_config(tmp_path, "https://www.goodthoughts.blog/\n")
    followed = [bi.Subscription("https://rychappell.substack.com/feed", "https://rychappell.substack.com/", "Good Thoughts")]
    discoveries = {"https://www.goodthoughts.blog/": bi.Discovery(feed_url="https://www.goodthoughts.blog/feed", page_url="https://www.goodthoughts.blog/",
                                                                  aliases=("https://rychappell.substack.com/",))}
    client = StubClient(followed)
    report = bi.run(config, client, dry_run=False, discover=stub_discover(discoveries))
    assert client.subscribed == [] and report.already_followed == [("https://www.goodthoughts.blog/", "Good Thoughts")]


def test_substack_alias_reads_only_the_publications_own_subdomain():
    page = ('<script>window._preloads = {"subdomain":"recommended"}</script>'
            '<script>window._analyticsConfig = JSON.parse("{\\"properties\\":{\\"subdomain\\":\\"rychappell\\"}}")</script>')
    config = bi.SUBSTACK_ANALYTICS_CONFIG.search(page)
    assert bi.SUBSTACK_SUBDOMAIN.search(config.group(1)).group(1) == "rychappell"


def test_shared_host_feeds_identified_by_query_are_different_sites():
    """LessWrong's per-author feeds differ only in the query; one author's feed must not match another's."""
    followed = bi.FollowedSites([bi.Subscription("https://www.lesswrong.com/feed.xml?userId=f7Mag7bDZKv59Bsaw", "https://www.lesswrong.com", "LessWrong")])
    assert followed.match_site("https://www.lesswrong.com/feed.xml?userId=pnFbJAtNHGDK8PHQx") is None
    assert followed.match_site("https://www.lesswrong.com/feed.xml?userId=f7Mag7bDZKv59Bsaw") == "LessWrong"
    assert bi.site_key("https://www.greaterwrong.com/users/steve2152?show=posts&format=rss") == "greaterwrong.com/users/steve2152"


def test_listed_feed_is_matched_by_feed_not_by_its_website(tmp_path):
    """Podcasts of one network link the same website; following one show must not count as following another."""
    config = make_config(tmp_path, "https://feeds.megaphone.fm/history102\n")
    followed = [bi.Subscription("https://feeds.megaphone.fm/secondopinion", "https://www.turpentine.co/", "Lifers")]
    discoveries = {"https://feeds.megaphone.fm/history102": bi.Discovery(feed_url="https://feeds.megaphone.fm/history102", page_url="https://feeds.megaphone.fm/history102")}
    client = StubClient(followed)
    report = bi.run(config, client, dry_run=False, discover=stub_discover(discoveries))
    assert client.subscribed == ["https://feeds.megaphone.fm/history102"] and not report.already_followed


UNKNOWN_FUNCTION_ANSWER = {"xjxobj": [{"cmd": "dbg", "data": "Invalid function request received; no request processor found with this name."}]}


class StubInoreader:
    """Inoreader's web app: what its xajax calls answer, and whether its pages accept the session."""

    def __init__(self, signed_in: bool, xajax_answer: dict, page_status: int = 200):
        self.signed_in = signed_in
        self.xajax_answer = xajax_answer
        self.page_status = page_status

    def post(self, url: str, **kwargs) -> requests.Response:
        return self._response(200, json.dumps(self.xajax_answer))

    def get(self, url: str, **kwargs) -> requests.Response:
        if self.signed_in:
            return self._response(self.page_status, "<html></html>")
        return self._response(302, "", {"Location": "/login?sendback=%2Fsearch%2Ffeeds"})

    @staticmethod
    def _response(status: int, body: str, headers: dict[str, str] | None = None) -> requests.Response:
        response = requests.Response()
        response.status_code = status
        response._content = body.encode()
        response.headers.update(headers or {})
        return response


def web_app(inoreader: StubInoreader) -> bi.InoreaderWeb:
    web = object.__new__(bi.InoreaderWeb)
    web.http = inoreader
    web.limit = threading.Semaphore(1)
    return web


def search_failure(inoreader: StubInoreader) -> str:
    with pytest.raises(bi.WebFeedError) as failure:
        web_app(inoreader).search_feeds("https://www.inoreader.com/blog/")
    return failure.value.reason


def test_a_refused_web_call_tells_a_sign_out_from_an_inoreader_change():
    """Inoreader gives both the same answer, so only the sign-in check can tell them apart."""
    signed_out = search_failure(StubInoreader(signed_in=False, xajax_answer=UNKNOWN_FUNCTION_ANSWER))
    changed = search_failure(StubInoreader(signed_in=True, xajax_answer=UNKNOWN_FUNCTION_ANSWER))
    assert signed_out == bi.SIGNED_OUT_REASON
    assert changed != bi.SIGNED_OUT_REASON and UNKNOWN_FUNCTION_ANSWER["xjxobj"][0]["data"] in changed


def test_a_search_answer_without_results_is_an_inoreader_change_when_signed_in():
    answer = {"xjxobj": [{"cmd": "as", "id": "renamed_content", "data": "<div></div>"}]}
    assert search_failure(StubInoreader(signed_in=True, xajax_answer=answer)) != bi.SIGNED_OUT_REASON


def test_an_inoreader_outage_is_not_reported_as_a_sign_out_or_a_change():
    outage = search_failure(StubInoreader(signed_in=True, xajax_answer=UNKNOWN_FUNCTION_ANSWER, page_status=503))
    assert "HTTP 503" in outage
