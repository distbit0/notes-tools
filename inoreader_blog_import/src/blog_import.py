"""Subscribe the owner's Inoreader account to the blogs listed in a notes file, then remove each handled line.

Each run reads the list and, for every line that is a single URL whose site the account doesn't
already follow, finds a feed: first with Inoreader's own feed search, then by looking for the feed on
the site itself, and only when both fail by making an Inoreader web feed from the list of posts that
Inoreader's web feed builder detects on the page. It subscribes the account and deletes the line. A line the run
cannot handle stays in the file with the reason appended as "[not imported: ...]", and later runs
skip it until that bracket is removed. Pages that fail in ways that may be temporary (timeouts,
server errors, refusals) are retried on later runs and annotated only once they have kept failing
for `transient_failure_days`. Inoreader allows about 100 subscription writes a day, so a run that
reaches that limit leaves the remaining lines for the next run.

Inoreader's API can neither search for feeds nor make web feeds, so those two steps use Inoreader's
web app, signed in through Brave's cookies. Without them the run still subscribes to feeds it finds on
sites, leaves feedless sites waiting, and exits with status 2, saying whether Brave is signed out or
Inoreader changed its web app.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import http.server
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

import feedparser
import requests
from bs4 import BeautifulSoup

PROJECT_ROOT = Path(__file__).resolve().parent.parent
INOREADER_BASE_URL = "https://www.inoreader.com"
ANNOTATION_PREFIX = "[not imported:"
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
FETCH_TIMEOUT_SECONDS = 30
DISCOVERY_WORKERS = 12
MAX_FEED_CANDIDATES = 14
FEED_LINK_TYPES = {"application/rss+xml", "application/atom+xml", "application/feed+json", "application/rdf+xml"}
COMMON_FEED_PATHS = ("feed", "feed/", "rss", "rss.xml", "feed.xml", "atom.xml", "index.xml", "feeds/posts/default")
URL_TOKEN = re.compile(r"^(https?://)?[\w-]+(\.[\w-]+)+(:\d+)?(/\S*)?$", re.IGNORECASE)
URL_ANYWHERE = re.compile(r"(https?://\S+|\b[\w-]+(\.[\w-]+)*\.[a-z]{2,}/\S*)", re.IGNORECASE)
YOUTUBE_CHANNEL_PATH = re.compile(r"/channel/(UC[\w-]{22})")
YOUTUBE_FEED_URL = "https://www.youtube.com/feeds/videos.xml?channel_id={}"
BRAVE_COOKIES_PATH = Path.home() / ".config/BraveSoftware/Brave-Browser/Default/Cookies"
INOREADER_WEB_CONCURRENCY = 3
INOREADER_SEARCH_FEED = re.compile(r"add_subscription\('((?:[^'\\]|\\.)*)'")
WEB_FEED_MIN_POSTS = 3
SIGNED_OUT_REASON = f"Brave is signed out of Inoreader; sign in at {INOREADER_BASE_URL}/login in Brave"
APPLE_PODCAST_ID = re.compile(r"/id(\d+)")
# Hosts that carry many unrelated sites, keyed by how many path segments name one site there.
SHARED_HOST_PATH_SEGMENTS = {
    "youtube.com": 1, "medium.com": 1, "paragraph.xyz": 1, "paragraph.com": 1, "mirror.xyz": 1,
    "hackmd.io": 1, "github.com": 1, "substack.com": 1, "x.com": 1, "twitter.com": 1,
    "greaterwrong.com": 2, "lesswrong.com": 2, "podcasts.apple.com": 4, "open.spotify.com": 2,
    "soundcloud.com": 1, "vimeo.com": 1, "twitch.tv": 1, "odysee.com": 1, "rumble.com": 2,
    "bsky.app": 2, "patreon.com": 1, "linktr.ee": 1, "notion.so": 1, "hashnode.com": 1,
}
# Hosts that serve feeds for many sites; a feed there says nothing about other feeds on the same host.
FEED_HOSTING_HOSTS = {
    "feeds.feedburner.com", "feedburner.com", "feeds2.feedburner.com", "feeds.feedblitz.com", "api.paragraph.com",
    "rss.beehiiv.com", "feeds.megaphone.fm", "rss.art19.com", "feeds.simplecast.com", "anchor.fm", "feeds.transistor.fm",
    "feeds.libsyn.com", "feeds.buzzsprout.com", "feed.podbean.com", "feeds.acast.com", "feeds.soundcloud.com", "rss.com",
    "omnycontent.com", "feeds.captivate.fm", "feeds.redcircle.com", "feeds.fireside.fm", "feeds.blubrry.com", "rss.app",
    "feeds.substack.com", "api.substack.com", "feeds.podcastai.com", "rss2.flightcast.com", "politepol.com",
    "fetchrss.com", "rsshub.app", "feed43.com",
}
LIST_MARKER = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
# Pages that point at blogs without being one: a person has to expand them into the blogs' URLs.
POINTER_HOST_REASONS = {
    "x.com": "an X page has no feed; replace it with the URLs of the blogs it points to",
    "twitter.com": "an X page has no feed; replace it with the URLs of the blogs it points to",
    "imgur.com": "an image; replace it with the URLs of the blogs it shows",
    "i.imgur.com": "an image; replace it with the URLs of the blogs it shows",
}
NEEDS_EXPANDING_REASON = "not a single blog URL; replace it with the blogs' own URLs"


@dataclass(frozen=True)
class Config:
    blogs_file: Path
    skip_sections: frozenset[str]
    state_dir: Path
    redirect_uri: str
    zone2_reserve: int
    transient_failure_days: int
    folder: str  # Inoreader folder new subscriptions are filed in for review


@dataclass(frozen=True)
class Entry:
    raw: str  # the line exactly as in the file, without its newline
    url: str | None  # the normalised URL when the line is a single URL


@dataclass(frozen=True)
class Discovery:
    feed_url: str | None = None
    page_url: str | None = None  # the page after redirects, used to recognise followed sites
    reason: str | None = None  # why no feed was found
    transient: bool = False  # the failure may go away by itself
    feedless: bool = False  # the page loaded but has no usable feed: a web feed may stand in
    source: str = "the site"  # who found the feed
    aliases: tuple[str, ...] = ()  # other URLs of the same site (a Substack custom domain's substack.com address)


@dataclass(frozen=True)
class Subscription:
    feed_url: str
    html_url: str
    title: str
    stream_id: str = ""
    folders: tuple[str, ...] = ()


@dataclass
class RunReport:
    subscribed: list[tuple[str, str]] = field(default_factory=list)
    already_followed: list[tuple[str, str]] = field(default_factory=list)
    annotated: list[tuple[str, str]] = field(default_factory=list)
    waiting: list[tuple[str, str]] = field(default_factory=list)

    def lines(self) -> list[str]:
        sections = [
            ("Subscribed", [f"{raw} -> {feed}" for raw, feed in self.subscribed]),
            ("Already followed", [f"{raw} (as {title!r})" for raw, title in self.already_followed]),
            ("Left in the file with a reason", [f"{raw} [not imported: {reason}]" for raw, reason in self.annotated]),
            ("Waiting for a later run", [f"{raw}: {reason}" for raw, reason in self.waiting]),
        ]
        output: list[str] = []
        for heading, items in sections:
            output.append(f"{heading} ({len(items)}):")
            output.extend(f"  {item}" for item in items)
        return output


def load_config() -> Config:
    raw = json.loads((PROJECT_ROOT / "config.json").read_text())
    return Config(
        blogs_file=Path(raw["blogs_file"]).expanduser(),
        skip_sections=frozenset(section.strip().lower() for section in raw["skip_sections"]),
        state_dir=Path(raw["state_dir"]).expanduser(),
        redirect_uri=raw["inoreader_redirect_uri"],
        zone2_reserve=int(raw["zone2_reserve"]),
        transient_failure_days=int(raw["transient_failure_days"]),
        folder=raw["folder"],
    )


def required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"{name} is not set; put it in .env (see README).")
    return value


# ---------------------------------------------------------------- the list file


def body_lines(text: str) -> list[str]:
    """The file's lines after any YAML frontmatter."""
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        for index in range(1, len(lines)):
            if lines[index].strip() == "---":
                return lines[index + 1:]
    return lines


def normalised_url(token: str) -> str:
    return token if token.lower().startswith(("http://", "https://")) else f"https://{token}"


def parse_entries(text: str, skip_sections: frozenset[str]) -> list[Entry]:
    """Lines to act on. A line with no URL is a section heading; lines under a heading named in
    skip_sections, blank lines and lines already annotated are left alone. A line holding one URL
    becomes an entry with that URL; any other line with a URL is an entry needing expansion."""
    entries: list[Entry] = []
    section: str | None = None
    for raw in body_lines(text):
        stripped = raw.strip()
        if not stripped or ANNOTATION_PREFIX in stripped:
            continue
        if not URL_ANYWHERE.search(stripped) and not URL_TOKEN.match(stripped):
            section = stripped.lower().rstrip(":")
            continue
        if section in skip_sections:
            continue
        candidate = LIST_MARKER.sub("", stripped)
        entries.append(Entry(raw=raw, url=normalised_url(candidate) if URL_TOKEN.match(candidate) else None))
    return entries


def apply_file_changes(path: Path, removals: Iterable[str], annotations: dict[str, str]) -> None:
    """Remove handled lines and annotate the rest, matching each by its exact text in the file as it
    is now, so edits other programs made since the run read it are kept."""
    removals = list(removals)
    if not removals and not annotations:
        return
    text = path.read_text()
    lines = text.splitlines()
    for raw in removals:
        if raw in lines:
            lines.remove(raw)
    for raw, reason in annotations.items():
        if raw in lines:
            lines[lines.index(raw)] = f"{raw.rstrip()} {ANNOTATION_PREFIX} {reason}]"
    new_text = "\n".join(lines) + ("\n" if lines and text.endswith("\n") else "")
    temporary_path = path.with_name(f".{path.name}.tmp")
    temporary_path.write_text(new_text)
    temporary_path.replace(path)


# ---------------------------------------------------------------- recognising followed sites


def bare_host(url: str) -> str:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host.removeprefix("www.").removeprefix("m.")


def site_key(url: str) -> str:
    """What identifies one site: the host, plus leading path segments on hosts shared by many sites,
    and the channel id on YouTube."""
    parts = urllib.parse.urlsplit(normalised_url(url))
    host = bare_host(parts.geturl())
    channel = YOUTUBE_CHANNEL_PATH.search(parts.path) or re.search(r"channel_id=(UC[\w-]{22})", parts.query)
    if host.endswith("youtube.com") and channel:
        return f"youtube:{channel.group(1)}"
    if host in FEED_HOSTING_HOSTS:
        return f"{host}{parts.path.rstrip('/')}".lower()
    segments = SHARED_HOST_PATH_SEGMENTS.get(host)
    if segments is None:
        return host
    path_parts = [part.lower() for part in parts.path.split("/") if part][:segments]
    key = "/".join([host, *path_parts])
    if len(path_parts) < segments and parts.query:
        # The path is too short to name a site, so the query does (lesswrong.com/feed.xml?userId=…).
        key += "?" + "&".join(sorted(parts.query.lower().split("&")))
    return key


def feed_key(url: str) -> str:
    parts = urllib.parse.urlsplit(normalised_url(url.removeprefix("feed/")))
    path = re.sub(r"/{2,}", "/", parts.path).rstrip("/")
    return f"{bare_host(parts.geturl())}{path}{'?' + parts.query if parts.query else ''}".lower()


class FollowedSites:
    def __init__(self, subscriptions: Iterable[Subscription]):
        subscriptions = list(subscriptions)
        self.by_feed: dict[str, str] = {}
        self.by_site: dict[str, str] = {}
        # A feed host that serves feeds for several followed sites is a hosting service.
        sites_by_feed_host: dict[str, set[str]] = {}
        for subscription in subscriptions:
            sites_by_feed_host.setdefault(bare_host(subscription.feed_url), set()).add(bare_host(subscription.html_url))
        self.feed_hosting_hosts = FEED_HOSTING_HOSTS | {host for host, sites in sites_by_feed_host.items() if len(sites) > 1}
        for subscription in subscriptions:
            self.add(subscription)

    def add(self, subscription: Subscription) -> None:
        """Index the feed, its site, and the feed's own host unless that is a feed hosting service
        (feedburner, api.paragraph.com), where one feed says nothing about other sites."""
        self.by_feed[feed_key(subscription.feed_url)] = subscription.title
        site_urls = [subscription.html_url] if subscription.html_url else []
        if bare_host(subscription.feed_url) not in self.feed_hosting_hosts:
            site_urls.append(subscription.feed_url)
        for url in site_urls:
            self.by_site.setdefault(site_key(url), subscription.title)

    def match_site(self, url: str) -> str | None:
        return self.by_site.get(site_key(url))

    def match_feed(self, url: str) -> str | None:
        return self.by_feed.get(feed_key(url))


def subscription_from_api(item: dict[str, Any]) -> Subscription:
    feed_url = item.get("url") or item["id"].removeprefix("feed/")
    if feed_url.startswith("webfeed://"):
        feed_url = urllib.parse.unquote(feed_url.removeprefix("webfeed://")).rsplit("--", 1)[0]
    return Subscription(feed_url=feed_url, html_url=item.get("htmlUrl") or "", title=item.get("title") or feed_url,
                        stream_id=item["id"], folders=tuple(category.get("label", "") for category in item.get("categories") or []))


# ---------------------------------------------------------------- feed discovery


class PageError(Exception):
    def __init__(self, reason: str, transient: bool, final_url: str | None = None):
        super().__init__(reason)
        self.reason = reason
        self.transient = transient
        self.final_url = final_url  # where redirects ended, when the server answered


def fetch(session: requests.Session, url: str) -> requests.Response:
    try:
        response = session.get(url, timeout=FETCH_TIMEOUT_SECONDS, headers={"User-Agent": USER_AGENT})
    except requests.RequestException as error:
        raise PageError(f"could not load the page ({type(error).__name__})", transient=True) from error
    if response.status_code in (404, 410):
        raise PageError(f"the page no longer exists (HTTP {response.status_code})", transient=False, final_url=response.url)
    if response.status_code == 402:
        raise PageError("the site is suspended (HTTP 402)", transient=False, final_url=response.url)
    if response.status_code >= 400:
        raise PageError(f"the site refused the request (HTTP {response.status_code})", transient=True)
    return response


def parsed_feed(response: requests.Response) -> Any | None:
    content_type = response.headers.get("Content-Type", "").lower()
    if "html" in content_type and not response.content.lstrip()[:5].startswith(b"<?xml"):
        return None
    parsed = feedparser.parse(response.content)
    return parsed if parsed.get("version") else None


def feed_links(html: str, page_url: str) -> list[str]:
    links: list[str] = []
    for link in BeautifulSoup(html, "html.parser").find_all("link", href=True):
        rel = link.get("rel") or []
        link_type = (link.get("type") or "").lower().split(";")[0].strip()
        if "alternate" in rel and link_type in FEED_LINK_TYPES and "comment" not in (link.get("title") or "").lower():
            links.append(urllib.parse.urljoin(page_url, link["href"]))
    return links


def preferred_order(candidates: list[str], page_url: str) -> list[str]:
    """Feeds under the listed page's own path first (a WordPress category page lists the whole blog's
    feed before the category's), then the rest in page order, without duplicates."""
    page_path = urllib.parse.urlsplit(page_url).path.rstrip("/")
    specific = [url for url in candidates if page_path and urllib.parse.urlsplit(url).path.startswith(page_path + "/")]
    return list(dict.fromkeys(specific + candidates))


def first_valid_feed(session: requests.Session, candidates: Iterable[str], require_posts: bool = False) -> str | None:
    """The first candidate that is a feed, after redirects; with require_posts, the first holding posts."""
    for candidate in list(dict.fromkeys(candidates))[:MAX_FEED_CANDIDATES]:
        try:
            response = fetch(session, candidate)
        except PageError:
            continue
        feed = parsed_feed(response)
        if feed is not None and (feed.entries or not require_posts):
            return response.url
    return None


def site_root(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}/"


def own_feed_on_shared_host(session: requests.Session, page_url: str, html: str) -> Discovery:
    """On a host with many authors (LessWrong, Medium, GitHub), a profile page usually links the whole
    site's feed. Accept only a linked feed whose site is this author's page; never guess paths or make
    a web feed there."""
    for candidate in feed_links(html, page_url)[:MAX_FEED_CANDIDATES]:
        try:
            response = fetch(session, candidate)
        except PageError:
            continue
        feed = parsed_feed(response)
        if feed is not None and site_key(feed.feed.get("link") or "") == site_key(page_url):
            return Discovery(feed_url=response.url, page_url=page_url)
    return Discovery(page_url=page_url, reason=f"{bare_host(page_url)} links no feed for this author alone, and web feeds aren't made on shared hosts")


def discover_generic(session: requests.Session, url: str) -> Discovery:
    """Find the page's feed. When a page under a site's own domain is gone (a moved blog section or a
    deleted post), follow the site's main feed instead."""
    try:
        response = fetch(session, url)
    except PageError as error:
        roots = [root for root in dict.fromkeys([site_root(url), site_root(error.final_url or url)])
                 if root not in (url, url + "/") and bare_host(root) not in SHARED_HOST_PATH_SEGMENTS]
        if error.transient or not roots:
            raise
        for root in roots:
            try:
                discovery = discover_generic(session, root)
            except PageError:
                continue
            if discovery.feed_url:
                return discovery
        raise
    if parsed_feed(response) is not None:
        return Discovery(feed_url=response.url, page_url=response.url)
    page_url = response.url
    if bare_host(page_url) in SHARED_HOST_PATH_SEGMENTS:
        return own_feed_on_shared_host(session, page_url, response.text)
    root = site_root(page_url)
    candidates = preferred_order(feed_links(response.text, page_url), url)
    if not candidates and page_url != root:
        try:
            candidates = feed_links(fetch(session, root).text, root)
        except PageError:
            pass
    directory = page_url if page_url.endswith("/") else page_url.rsplit("/", 1)[0] + "/"
    guesses = [urllib.parse.urljoin(base, path) for base in dict.fromkeys([directory, root]) for path in COMMON_FEED_PATHS]
    # A blog whose only feed is empty (a misconfigured static site) is as good as feedless; YouTube
    # channels and podcasts are handled before this and may follow an empty feed.
    feed_url = first_valid_feed(session, candidates + guesses, require_posts=True)
    if feed_url:
        return Discovery(feed_url=feed_url, page_url=page_url)
    if first_valid_feed(session, candidates):
        return Discovery(page_url=page_url, reason="its feed has no posts", feedless=True)
    return Discovery(page_url=page_url, reason="no RSS or Atom feed found", feedless=True)


def hosts_related(first: str, second: str) -> bool:
    return bool(first and second) and (first == second or first.endswith("." + second) or second.endswith("." + first))


def checked_search_result(session: requests.Session, feed_url: str, listed_url: str) -> Discovery | None:
    """Accept a feed Inoreader's search suggested only if it belongs to the listed site (the feed or
    the site it names is on the same host, or is the same site on a shared host) and still works:
    reject one that is gone, is not a feed, or has no posts. The accepted feed is given by its URL after
    redirects and with the site it names, which is how a blog that moved to its own domain is
    recognised as followed. When the feed merely refuses or times out on this machine, trust Inoreader,
    which fetches it from its own servers, if it is on the site's host."""
    listed_host = bare_host(listed_url)
    try:
        response = fetch(session, feed_url)
    except PageError as error:
        if error.transient and listed_host not in SHARED_HOST_PATH_SEGMENTS and hosts_related(bare_host(feed_url), listed_host):
            return Discovery(feed_url=feed_url, page_url=listed_url, source="Inoreader's search")
        return None
    feed = parsed_feed(response)
    if feed is None or not feed.entries:
        return None
    site_link = feed.feed.get("link") or ""
    if listed_host in SHARED_HOST_PATH_SEGMENTS:
        related = bool(site_link) and site_key(site_link) == site_key(listed_url)
    else:
        related = any(hosts_related(bare_host(url), listed_host) for url in (feed_url, response.url, site_link))
    if not related:
        return None
    return Discovery(feed_url=response.url, page_url=site_link or listed_url, source="Inoreader's search")


def platform_feed(session: requests.Session, url: str) -> Discovery | None:
    """Feeds that follow from the URL itself on video and podcast platforms, where Inoreader's search
    returns other channels' feeds (an Invidious channel) or Apple's own podcasts (an Apple Podcasts show)."""
    host = bare_host(url)
    channel = YOUTUBE_CHANNEL_PATH.search(urllib.parse.urlsplit(url).path)
    if channel:
        feed_url = YOUTUBE_FEED_URL.format(channel.group(1))
        if first_valid_feed(session, [feed_url]):
            return Discovery(feed_url=feed_url, page_url=f"https://www.youtube.com/channel/{channel.group(1)}", source="the channel id")
        return Discovery(reason="YouTube's feed for this channel did not load", transient=True)
    podcast = APPLE_PODCAST_ID.search(url) if host == "podcasts.apple.com" else None
    if podcast:
        results = fetch(session, f"https://itunes.apple.com/lookup?id={podcast.group(1)}").json().get("results") or []
        feed_url = first_valid_feed(session, [result["feedUrl"] for result in results if result.get("feedUrl")])
        if feed_url:
            return Discovery(feed_url=feed_url, page_url=url, source="Apple's podcast directory")
        return Discovery(reason="Apple lists no working feed for this podcast")
    if host == "medium.com":
        publication = urllib.parse.urlsplit(url).path.strip("/").split("/")[0]
        feed_url = first_valid_feed(session, [f"https://medium.com/feed/{publication}"])
        if feed_url:
            return Discovery(feed_url=feed_url, page_url=url, source="Medium's feed URL pattern")
    if host.endswith("youtube.com"):
        # The channel page names its channel id; a channel with no uploads yet still gets its feed.
        response = fetch(session, url)
        canonical = re.search(r'<link rel="canonical" href="https://www\.youtube\.com/channel/(UC[\w-]{22})"', response.text)
        if canonical:
            return Discovery(feed_url=YOUTUBE_FEED_URL.format(canonical.group(1)), page_url=f"https://www.youtube.com/channel/{canonical.group(1)}", source="the channel page")
        return Discovery(reason="YouTube's page names no channel")
    return None


SUBSTACK_ANALYTICS_CONFIG = re.compile(r'window\._analyticsConfig = JSON\.parse\("(.*?)"\)')
SUBSTACK_SUBDOMAIN = re.compile(r'\\"subdomain\\":\\"([a-z0-9-]+)\\"')


def substack_alias(session: requests.Session, url: str) -> str | None:
    """A Substack publication on its own domain names its substack.com subdomain in the page's analytics
    config; the account may follow it under either address. Other subdomains on the page belong to
    recommended publications, so only the analytics config is read."""
    try:
        response = fetch(session, site_root(url))
    except PageError:
        return None
    config = SUBSTACK_ANALYTICS_CONFIG.search(response.text)
    subdomain = config and SUBSTACK_SUBDOMAIN.search(config.group(1))
    return f"https://{subdomain.group(1)}.substack.com/" if subdomain else None


def listed_feed_url(session: requests.Session, url: str) -> str | None:
    """The listed URL itself, after redirects, when it is a feed rather than a page."""
    try:
        response = fetch(session, url)
    except PageError:
        return None
    return response.url if parsed_feed(response) is not None else None


def discover_feed(session: requests.Session, url: str, web: "InoreaderWeb | None" = None) -> Discovery:
    """Platform URLs first, then Inoreader's feed search, then the site's own feed links and common feed
    paths. A site with none of these comes back feedless, for a web feed."""
    host = bare_host(url)
    if host in POINTER_HOST_REASONS:
        return Discovery(reason=POINTER_HOST_REASONS[host])
    try:
        platform = platform_feed(session, url)
        if platform is not None:
            return platform
        listed_feed = listed_feed_url(session, url)
        if listed_feed:
            # Matched by the feed alone: a network's shows all link the same website.
            return Discovery(feed_url=listed_feed, page_url=listed_feed)
        discovery = None
        if web is not None:
            for feed_url in web.search_feeds(url):
                discovery = checked_search_result(session, feed_url, url)
                if discovery is not None:
                    break
        discovery = discovery or discover_generic(session, url)
    except PageError as error:
        return Discovery(reason=error.reason, transient=error.transient)
    page_host = bare_host(discovery.page_url or url)
    if discovery.feed_url and not page_host.endswith("substack.com") and page_host not in SHARED_HOST_PATH_SEGMENTS:
        alias = substack_alias(session, discovery.page_url or url)
        if alias:
            discovery = dataclasses.replace(discovery, aliases=(alias,))
    return discovery


# ---------------------------------------------------------------- Inoreader


class InoreaderError(Exception):
    pass


class DailyLimitError(InoreaderError):
    """The app's daily request quota is used up; it resets the next day."""


class InoreaderClient:
    """OAuth client with read and write access to the owner's Inoreader account. The app's credentials
    come from the environment; the rotating tokens live in a private state file."""

    def __init__(self, config: Config):
        self.config = config
        self.app_id = required_env("INOREADER_APP_ID")
        self.app_key = required_env("INOREADER_APP_KEY")
        self.client_secret = required_env("INOREADER_CLIENT_SECRET")
        self.token_path = config.state_dir / "inoreader-oauth.json"
        self.zone2_usage: int | None = None
        self.zone2_limit: int | None = None

    def authorize(self) -> None:
        state = secrets.token_urlsafe(16)
        query = urllib.parse.urlencode({
            "client_id": self.app_id, "redirect_uri": self.config.redirect_uri,
            "response_type": "code", "scope": "read write", "state": state,
        })
        print(f"Open this URL in a browser signed in to Inoreader and press Authorize:\n{INOREADER_BASE_URL}/oauth2/auth?{query}", flush=True)
        received: dict[str, str] = {}

        class CallbackHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                received.update({key: values[0] for key, values in urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).items()})
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"The blog import can now subscribe your Inoreader account to feeds. You can close this tab.")

            def log_message(self, *args: Any) -> None:
                pass

        redirect = urllib.parse.urlsplit(self.config.redirect_uri)
        http.server.HTTPServer((redirect.hostname, redirect.port), CallbackHandler).handle_request()
        if received.get("state") != state or "code" not in received:
            raise SystemExit(f"Inoreader authorization failed: {received.get('error', 'state mismatch or no code')}")
        self._store_tokens(self._token_request({
            "grant_type": "authorization_code", "code": received["code"],
            "redirect_uri": self.config.redirect_uri, "scope": "",
        }))
        print(f"Authorized; tokens saved to {self.token_path}")

    def _token_request(self, fields: dict[str, str]) -> dict[str, Any]:
        response = requests.post(
            f"{INOREADER_BASE_URL}/oauth2/token",
            data={**fields, "client_id": self.app_id, "client_secret": self.client_secret},
            timeout=30,
        )
        if response.status_code != 200:
            raise InoreaderError(f"Inoreader token request failed (HTTP {response.status_code}); run `authorize` again if this persists.")
        return response.json()

    def _store_tokens(self, payload: dict[str, Any]) -> None:
        self.config.state_dir.mkdir(parents=True, exist_ok=True)
        tokens = {
            "access_token": payload["access_token"],
            "refresh_token": payload["refresh_token"],
            "expires_at": time.time() + int(payload["expires_in"]) - 60,
        }
        temporary_path = self.token_path.with_suffix(".tmp")
        temporary_path.write_text(json.dumps(tokens))
        temporary_path.chmod(0o600)
        temporary_path.replace(self.token_path)

    def _access_token(self) -> str:
        if not self.token_path.exists():
            raise SystemExit("Inoreader is not authorized yet; run `blog_import.py authorize`.")
        tokens = json.loads(self.token_path.read_text())
        if time.time() < tokens["expires_at"]:
            return tokens["access_token"]
        payload = self._token_request({"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]})
        self._store_tokens({"refresh_token": tokens["refresh_token"], **payload})
        return payload["access_token"]

    def _request(self, method: str, endpoint: str, **kwargs: Any) -> requests.Response:
        headers = {"Authorization": f"Bearer {self._access_token()}", "AppId": self.app_id, "AppKey": self.app_key}
        response = requests.request(method, f"{INOREADER_BASE_URL}/reader/api/0/{endpoint}", headers=headers, timeout=60, **kwargs)
        # Count each write here too: write responses don't reliably carry the usage headers, and other
        # apps on the same quota (Germane) write as well.
        counted = (self.zone2_usage or 0) + 1 if method == "POST" else self.zone2_usage
        if "X-Reader-Zone2-Usage" in response.headers:
            self.zone2_usage = max(int(response.headers["X-Reader-Zone2-Usage"]), counted or 0)
            self.zone2_limit = int(response.headers["X-Reader-Zone2-Limit"])
        else:
            self.zone2_usage = counted
        if response.status_code == 429:
            raise DailyLimitError("Inoreader's daily API limit is reached")
        if response.status_code in (401, 403):
            raise InoreaderError(f"Inoreader refused the request (HTTP {response.status_code}): {response.text[:200]}; run `authorize` again")
        if response.status_code != 200:
            raise InoreaderError(f"Inoreader {endpoint} failed (HTTP {response.status_code}): {response.text[:200]}")
        return response

    def subscriptions(self) -> list[Subscription]:
        return [subscription_from_api(item) for item in self._request("GET", "subscription/list").json()["subscriptions"]]

    def writes_left(self) -> int:
        if self.zone2_usage is None or self.zone2_limit is None:
            return 0
        return self.zone2_limit - self.zone2_usage - self.config.zone2_reserve

    def subscribe(self, feed_url: str) -> bool:
        """Subscribe to a feed and file it in the review folder, in one write."""
        return self.add_to_folder(f"feed/{feed_url}", action="subscribe")

    def add_to_folder(self, stream_id: str, action: str = "edit") -> bool:
        data = {"ac": action, "s": stream_id, "a": f"user/-/label/{self.config.folder}"}
        return self._request("POST", "subscription/edit", data=data).text.strip() == "OK"


class WebFeedError(Exception):
    def __init__(self, reason: str, transient: bool):
        super().__init__(reason)
        self.reason = reason
        self.transient = transient


@dataclass(frozen=True)
class WebFeed:
    page_url: str
    title: str
    first_posts: tuple[str, ...]


class InoreaderWeb:
    """Inoreader's web app, signed in with Brave's cookies, for the two things its API lacks: the feed
    search behind "Add feed" and the web feed builder. Both are the web app's own undocumented calls
    (xajax functions and /webfeeder/api), so a change on Inoreader's side shows up as failures here.
    Inoreader refuses a signed-out call exactly as it refuses a function that doesn't exist, so a refused
    call is explained by checking the sign-in separately."""

    def __init__(self, cookie_file: Path = BRAVE_COOKIES_PATH):
        try:
            import browser_cookie3
            jar = browser_cookie3.brave(cookie_file=str(cookie_file), domain_name="inoreader.com")
        except Exception as error:
            raise WebFeedError(f"could not read Brave's Inoreader cookies ({type(error).__name__}: {error})", transient=True) from error
        self.http = requests.Session()
        self.http.cookies.update(jar)
        self.http.headers.update({"User-Agent": USER_AGENT, "Origin": INOREADER_BASE_URL, "Referer": f"{INOREADER_BASE_URL}/search/feeds"})
        self.limit = threading.Semaphore(INOREADER_WEB_CONCURRENCY)
        self.search_feeds("https://www.inoreader.com/blog/")  # fails here when the web app can't be used

    def _signed_in(self) -> bool:
        """Whether Inoreader accepts Brave's session: signed out, the app's pages redirect to /login (the
        home page doesn't: it answers 200 either way)."""
        try:
            response = self.http.get(f"{INOREADER_BASE_URL}/search/feeds", allow_redirects=False, timeout=60)
        except requests.RequestException as error:
            raise WebFeedError(f"Inoreader's web app could not be reached ({type(error).__name__})", transient=True) from error
        if response.is_redirect and urllib.parse.urlsplit(response.headers["Location"]).path == "/login":
            return False
        if response.status_code != 200:
            raise WebFeedError(f"Inoreader's web app is not working (HTTP {response.status_code} for its feed search page)", transient=True)
        return True

    def _refusal(self, call: str, answer: str) -> WebFeedError:
        """Why a web app call gave no usable answer: Brave is signed out, or Inoreader changed the call."""
        if not self._signed_in():
            return WebFeedError(SIGNED_OUT_REASON, transient=True)
        return WebFeedError(f"Brave is signed in to Inoreader, but {call} no longer answers as expected, so Inoreader has probably "
                            f"changed its web app and InoreaderWeb in blog_import.py needs updating (answer: {answer[:200]})", transient=True)

    def _xajax(self, function: str, argument: dict[str, Any], timeout: int = 60) -> list[dict[str, Any]]:
        body = {"xjxfun": function, "xjxr": str(int(time.time() * 1000)), "xjxargs[]": json.dumps(argument)}
        with self.limit:
            try:
                response = self.http.post(f"{INOREADER_BASE_URL}/?xjxfun={function}", data=body, timeout=timeout)
            except requests.RequestException as error:
                raise WebFeedError(f"Inoreader's web app could not be reached ({type(error).__name__})", transient=True) from error
        if response.status_code >= 500:
            raise WebFeedError(f"Inoreader's web app is not working (HTTP {response.status_code} for {function})", transient=True)
        try:
            commands = response.json()["xjxobj"]
        except (ValueError, KeyError, TypeError):
            commands = None
        # A call refused for either reason gets only debug messages back.
        if not isinstance(commands, list) or all(command.get("cmd") == "dbg" for command in commands):
            raise self._refusal(function, response.text)
        return commands

    def search_feeds(self, url: str) -> list[str]:
        """Feed URLs that Inoreader's "Add feed" search offers for a site, best first."""
        commands = self._xajax("build_searcher_content", {
            "tab": "feeds", "url_prefix": "/search/feeds/preview/", "filter_type": "search", "filter_id": 0,
            "feed_params": {"view_unread": "1", "filter_type": "search", "filter_id": -3, "search_language": "", "articles_order": 0, "view_style": 4},
            "filter_title": "Follow websites", "filter_subtitle": "", "term": url, "offset": 0, "search_language": "", "ner_entities": [],
        })
        results = next((command.get("data") for command in commands if command.get("cmd") == "as" and command.get("id") == "search_content"), None)
        if not isinstance(results, str):
            raise self._refusal("build_searcher_content", json.dumps(commands))
        return list(dict.fromkeys(match.replace("\\/", "/").replace("\\", "") for match in INOREADER_SEARCH_FEED.findall(results)))

    def create_web_feed(self, url: str) -> WebFeed:
        """Follow a web feed built from the first list of posts the builder detects on the page that
        looks like posts: enough links, mostly to the same site, and not the navigation."""
        with self.limit:
            try:
                response = self.http.get(f"{INOREADER_BASE_URL}/webfeeder/api/scrape", params={"url": url}, timeout=180)
                groups = response.json().get("groups") or [] if response.ok else None
            except (requests.RequestException, ValueError) as error:
                raise WebFeedError(f"Inoreader's web feed builder failed ({type(error).__name__})", transient=True) from error
        if groups is None:
            reason = f"Inoreader's web feed builder failed (HTTP {response.status_code})" if self._signed_in() else SIGNED_OUT_REASON
            raise WebFeedError(reason, transient=True)

        def looks_like_posts(group: dict[str, Any]) -> bool:
            features = (group.get("detect") or {}).get("features") or {}
            return len(group.get("results") or []) >= WEB_FEED_MIN_POSTS and features.get("same_site", 0) >= 0.5 and not features.get("nav")

        group = next((group for group in groups if looks_like_posts(group)), None)
        if group is None:
            raise WebFeedError("Inoreader's web feed builder found no list of posts on the page", transient=False)
        commands = self._xajax("page2rss", {"action": "subscribe", "mode": "auto", "data": group}, timeout=120)
        if not re.search(r"view_tree_element\('subscription',\s*\d+\)", json.dumps(commands)):
            raise WebFeedError(f"Inoreader did not create the web feed: {json.dumps(commands)[:200]}", transient=True)
        return WebFeed(page_url=group.get("url") or url, title=group.get("title") or url,
                       first_posts=tuple(result.get("text", "") for result in group["results"][:3]))


# ---------------------------------------------------------------- the run


def load_failures(path: Path) -> dict[str, str]:
    return json.loads(path.read_text()) if path.exists() else {}


def save_failures(path: Path, failures: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(".tmp")
    temporary_path.write_text(json.dumps(failures, indent=1, sort_keys=True))
    temporary_path.replace(path)


def connect_web() -> tuple["InoreaderWeb | None", str | None]:
    try:
        return InoreaderWeb(), None
    except WebFeedError as error:
        return None, error.reason


def run(config: Config, client: InoreaderClient, dry_run: bool, web: "InoreaderWeb | None" = None, web_problem: str | None = None,
        discover: Callable[..., Discovery] = discover_feed, today: datetime.date | None = None) -> RunReport:
    """web is Inoreader's signed-in web app, or None with web_problem saying why it is unavailable."""
    today = today or datetime.date.today()
    entries = parse_entries(config.blogs_file.read_text(), config.skip_sections)
    followed = FollowedSites(client.subscriptions())
    failures_path = config.state_dir / "transient-failures.json"
    failures = load_failures(failures_path)
    report = RunReport()
    removals: list[str] = []
    annotations: dict[str, str] = {}
    web_feed_pages: list[str] = []

    def fail(entry: Entry, reason: str, transient: bool) -> None:
        if transient:
            first_failure = datetime.date.fromisoformat(failures.setdefault(entry.url, today.isoformat()))
            if (today - first_failure).days < config.transient_failure_days:
                report.waiting.append((entry.raw, f"{reason} (since {first_failure})"))
                return
            reason = f"{reason}, since {first_failure}"
        failures.pop(entry.url, None)
        annotations[entry.raw] = reason
        report.annotated.append((entry.raw, reason))

    def succeed(entry: Entry, description: str, subscription: Subscription) -> None:
        failures.pop(entry.url, None)
        followed.add(subscription)
        removals.append(entry.raw)
        report.subscribed.append((entry.raw, description))

    # Discover feeds only for sites the account doesn't already follow.
    to_discover = list(dict.fromkeys(entry.url for entry in entries if entry.url and not followed.match_site(entry.url)))
    session = requests.Session()
    with ThreadPoolExecutor(DISCOVERY_WORKERS) as pool:
        discoveries = dict(zip(to_discover, pool.map(lambda url: discover(session, url, web), to_discover)))

    limit_reached = False
    try:
        for entry in entries:
            if entry.url is None:
                fail(entry, NEEDS_EXPANDING_REASON, transient=False)
                continue
            title = followed.match_site(entry.url)
            discovery = discoveries.get(entry.url)
            if title is None and discovery is not None:
                title = ((discovery.feed_url and followed.match_feed(discovery.feed_url)) or (discovery.page_url and followed.match_site(discovery.page_url))
                         or next(filter(None, map(followed.match_site, discovery.aliases)), None))
            if title is not None:
                failures.pop(entry.url, None)
                removals.append(entry.raw)
                report.already_followed.append((entry.raw, title))
                continue
            assert discovery is not None
            if discovery.feedless:
                page_url = discovery.page_url or entry.url
                if web is None:
                    fail(entry, f"{discovery.reason}, and no web feed could be made: {web_problem}", transient=True)
                elif dry_run:
                    report.subscribed.append((entry.raw, f"a web feed of {page_url} (dry run)"))
                else:
                    try:
                        web_feed = web.create_web_feed(page_url)
                    except WebFeedError as error:
                        fail(entry, f"{discovery.reason}, and {error.reason}", error.transient)
                        continue
                    succeed(entry, f"a web feed of {web_feed.page_url} (first posts: {'; '.join(web_feed.first_posts)})",
                            Subscription(web_feed.page_url, web_feed.page_url, web_feed.title))
                    web_feed_pages.append(web_feed.page_url)
                continue
            if discovery.feed_url is None:
                fail(entry, discovery.reason or "no feed found", discovery.transient)
                continue
            if dry_run:
                succeed(entry, f"{discovery.feed_url} (found by {discovery.source}; dry run)", Subscription(discovery.feed_url, discovery.page_url or entry.url, discovery.feed_url))
                continue
            if limit_reached or client.writes_left() <= 0:
                report.waiting.append((entry.raw, f"Inoreader's daily write limit is reached; feed {discovery.feed_url}"))
                continue
            try:
                added = client.subscribe(discovery.feed_url)
            except DailyLimitError:
                limit_reached = True
                report.waiting.append((entry.raw, f"Inoreader's daily write limit is reached; feed {discovery.feed_url}"))
                continue
            if not added:
                fail(entry, f"Inoreader would not add the feed {discovery.feed_url}", transient=False)
                continue
            succeed(entry, f"{discovery.feed_url} (found by {discovery.source})", Subscription(discovery.feed_url, discovery.page_url or entry.url, discovery.feed_url))
    finally:
        # Save what was done even if Inoreader failed partway, so subscribed lines leave the file.
        if not dry_run:
            apply_file_changes(config.blogs_file, removals, annotations)
            save_failures(failures_path, failures)
    if not dry_run:
        unfiled_path = config.state_dir / "unfiled-web-feeds.json"
        unfiled = json.loads(unfiled_path.read_text()) if unfiled_path.exists() else []
        unfiled = file_web_feeds(client, list(dict.fromkeys(unfiled + web_feed_pages)), report)
        unfiled_path.write_text(json.dumps(unfiled, indent=1))
    return report


def file_web_feeds(client: InoreaderClient, pages: list[str], report: RunReport) -> list[str]:
    """The web app files a new web feed at the top level; move the web feeds this tool made into the
    review folder too, finding them in the subscription list by their page. Returns the pages whose
    web feed could not be filed yet (daily write limit), to retry on the next run."""
    if not pages:
        return []
    wanted = {feed_key(page): page for page in pages}
    unfiled = []
    for subscription in client.subscriptions():
        page = wanted.get(feed_key(subscription.html_url))
        if page is None or not subscription.stream_id.startswith("feed/webfeed://") or subscription.folders:
            continue
        try:
            filed = client.writes_left() > 0 and client.add_to_folder(subscription.stream_id)
        except DailyLimitError:
            filed = False
        if not filed:
            unfiled.append(page)
            report.waiting.append((page, "web feed made; it goes into the review folder on a later run (daily write limit)"))
    return unfiled


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("authorize", help="authorize read and write access to Inoreader in a browser")
    run_parser = commands.add_parser("run", help="subscribe to the listed blogs and update the list")
    run_parser.add_argument("--dry-run", action="store_true", help="report what would happen without subscribing or editing the file")
    args = parser.parse_args(argv)
    config = load_config()
    client = InoreaderClient(config)
    if args.command == "authorize":
        client.authorize()
        return
    web, web_problem = connect_web()
    try:
        report = run(config, client, dry_run=args.dry_run, web=web, web_problem=web_problem)
    except InoreaderError as error:
        print(f"Inoreader blog import failed: {error}", file=sys.stderr)
        raise SystemExit(1) from error
    print("\n".join(report.lines()))
    if web_problem:
        print(f"Inoreader's web app was unavailable, so feeds were not searched for in Inoreader and no web feeds were made: {web_problem}", file=sys.stderr)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
