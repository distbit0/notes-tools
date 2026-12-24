from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from http.cookiejar import Cookie
from pathlib import Path
from typing import Any, Iterable

import browser_cookie3
import requests
from bs4 import BeautifulSoup
from loguru import logger

from notes_utils import send_persistent_desktop_notification


BRAVE_COOKIES_PATH = (
    Path.home() / ".config/BraveSoftware/Brave-Browser/Default/Cookies"
)
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/144.0.0.0 Safari/537.36"
)
STATE_BUCKETS = (
    "x_reply",
    "x_dm",
    "x_chat",
    # Per-conversation cursors of the X DMs recorded in the DM ledger.
    "x_dm_ledger",
    "x_chat_ledger",
    "lesswrong_notification",
    "lesswrong_dm",
    "ethresearch_notification",
    "ethresearch_pm",
)
TRANSIENT_HTTP_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
GET_ATTEMPTS = 3
GET_RETRY_DELAY_SECONDS = 2
# gnome-keyring occasionally drops a lookup (its journal says "assertion 'client'
# failed"). browser_cookie3 then falls back to a default key that decrypts nothing.
COOKIE_READ_ATTEMPTS = 3
COOKIE_READ_RETRY_DELAY_SECONDS = 2


# Brave keeps no cookie longer than 180 days, whatever the site asks for, so a
# browser login lapses about six months after sign-in unless the site renews it.
LOGIN_EXPIRY_WARNING_DAYS = 7


@dataclass(frozen=True)
class BrowserCookies:
    header: str
    values_by_name: dict[str, str]
    expires_by_name: dict[str, int | None]


@dataclass(frozen=True)
class ItemCursor:
    record_key: str
    timestamp_ms: int
    item_id: str


@dataclass(frozen=True)
class SocialNotification:
    source: str
    kind: str
    label: str
    url: str
    cursor: ItemCursor
    conversation_id: str | None = None


def require_non_empty_string(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError(f"{field_name} is missing")
    return value.strip()


def parse_int(value: Any, *, field_name: str) -> int:
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str) and value.isdigit():
        parsed = int(value)
    else:
        raise RuntimeError(f"Invalid {field_name}: {value}")
    if parsed < 0:
        raise RuntimeError(f"{field_name} must be non-negative: {value}")
    return parsed


def parse_iso_timestamp_ms(value: Any, *, field_name: str) -> int:
    timestamp = require_non_empty_string(value, field_name=field_name)
    if timestamp.endswith("Z"):
        timestamp = f"{timestamp[:-1]}+00:00"
    parsed = datetime.fromisoformat(timestamp)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


def cursor_sort_key(cursor: ItemCursor) -> tuple[int, str]:
    return cursor.timestamp_ms, cursor.item_id


def is_newer_than_cursor(cursor: ItemCursor, previous: ItemCursor | None) -> bool:
    return previous is None or cursor_sort_key(cursor) > cursor_sort_key(previous)


def empty_state() -> dict[str, dict[str, ItemCursor]]:
    return {bucket: {} for bucket in STATE_BUCKETS}


def parse_cursor(record_key: str, payload: Any) -> ItemCursor:
    if not isinstance(payload, dict):
        raise RuntimeError(f"Invalid state record for {record_key}")

    stored_record_key = payload.get("record_key")
    timestamp_ms = payload.get("latest_item_timestamp_ms")
    item_id = payload.get("latest_item_id")
    read_flag = payload.get("read")

    if stored_record_key != record_key:
        raise RuntimeError(f"State record key mismatch for {record_key}")
    if not isinstance(timestamp_ms, int) or timestamp_ms < 0:
        raise RuntimeError(f"Invalid latest_item_timestamp_ms for {record_key}")
    if not isinstance(item_id, str) or not item_id.strip():
        raise RuntimeError(f"Invalid latest_item_id for {record_key}")
    if read_flag is not True:
        raise RuntimeError(f"Invalid read flag for {record_key}")

    return ItemCursor(
        record_key=record_key,
        timestamp_ms=timestamp_ms,
        item_id=item_id,
    )


def load_state(path: Path) -> dict[str, dict[str, ItemCursor]]:
    if not path.exists():
        return empty_state()

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid JSON state file: {path}") from exc

    if not isinstance(payload, dict):
        raise RuntimeError(f"State file must contain an object: {path}")

    state = empty_state()
    for bucket in STATE_BUCKETS:
        raw_bucket = payload.get(bucket, {})
        if not isinstance(raw_bucket, dict):
            raise RuntimeError(f"Invalid {bucket} state in {path}")
        state[bucket] = {
            str(record_key): parse_cursor(str(record_key), record)
            for record_key, record in raw_bucket.items()
        }

    return state


def serialize_state(
    state: dict[str, dict[str, ItemCursor]],
) -> dict[str, dict[str, dict[str, int | str | bool]]]:
    serialized: dict[str, dict[str, dict[str, int | str | bool]]] = {}
    for bucket in STATE_BUCKETS:
        serialized[bucket] = {
            record_key: {
                "record_key": cursor.record_key,
                "latest_item_timestamp_ms": cursor.timestamp_ms,
                "latest_item_id": cursor.item_id,
                "read": True,
            }
            for record_key, cursor in sorted(state[bucket].items())
        }
    return serialized


def save_state(path: Path, state: dict[str, dict[str, ItemCursor]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(serialize_state(state), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def update_state_cursor(
    state: dict[str, dict[str, ItemCursor]],
    bucket: str,
    cursor: ItemCursor,
) -> None:
    existing = state[bucket].get(cursor.record_key)
    if is_newer_than_cursor(cursor, existing):
        state[bucket][cursor.record_key] = cursor


def cookie_domain_matches(cookie_domain: str, hosts: Iterable[str]) -> bool:
    normalized_domain = cookie_domain.lstrip(".")
    return any(
        normalized_domain == host or normalized_domain.endswith(f".{host}")
        for host in hosts
    )


def read_brave_cookie_jar(host: str) -> Iterable[Cookie]:
    for attempt in range(1, COOKIE_READ_ATTEMPTS + 1):
        try:
            return browser_cookie3.brave(
                cookie_file=str(BRAVE_COOKIES_PATH),
                domain_name=host,
            )
        except browser_cookie3.BrowserCookieError as error:
            if attempt == COOKIE_READ_ATTEMPTS:
                raise
            logger.warning(
                f"Reading Brave's {host} cookies failed ({error}); retrying in "
                f"{COOKIE_READ_RETRY_DELAY_SECONDS} seconds "
                f"(attempt {attempt + 1}/{COOKIE_READ_ATTEMPTS})"
            )
            time.sleep(COOKIE_READ_RETRY_DELAY_SECONDS)


def load_brave_cookies(hosts: tuple[str, ...]) -> BrowserCookies:
    if not BRAVE_COOKIES_PATH.exists():
        raise RuntimeError(f"Brave cookies database not found: {BRAVE_COOKIES_PATH}")

    cookie_records = {}
    for host in hosts:
        for cookie in read_brave_cookie_jar(host):
            if not cookie.value or not cookie_domain_matches(cookie.domain, hosts):
                continue
            key = (cookie.domain, cookie.path, cookie.name)
            cookie_records[key] = cookie

    cookies = sorted(
        cookie_records.values(),
        key=lambda cookie: (cookie.domain, cookie.path, cookie.name),
    )
    if not cookies:
        raise RuntimeError(f"No Brave cookies found for {', '.join(hosts)}")

    values_by_name = {cookie.name: cookie.value for cookie in cookies}
    return BrowserCookies(
        header="; ".join(f"{cookie.name}={cookie.value}" for cookie in cookies),
        values_by_name=values_by_name,
        expires_by_name={cookie.name: cookie.expires for cookie in cookies},
    )


def warn_if_login_expires_soon(
    source_name: str,
    cookies: BrowserCookies,
    login_cookie_name: str,
    sign_in_url: str,
    now: float,
) -> None:
    expires = cookies.expires_by_name.get(login_cookie_name)
    if expires is None or expires - now > LOGIN_EXPIRY_WARNING_DAYS * 86400:
        return
    expiry_date = datetime.fromtimestamp(expires).date().isoformat()
    logger.warning(
        f"{source_name} login in Brave expires {expiry_date}; sign out and back "
        f"in at {sign_in_url} in Brave to renew it"
    )
    try:
        send_persistent_desktop_notification(
            app_name=source_name,
            summary=f"{source_name} login in Brave expires {expiry_date}",
            category=source_name.lower(),
            on_click_url=sign_in_url,
        )
    except Exception as exc:
        logger.warning(f"Failed to send {source_name} login expiry notification: {exc}")


def request_json(
    session: requests.Session,
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    params: dict[str, str] | None = None,
    json_payload: dict[str, Any] | list[dict[str, Any]] | None = None,
) -> Any:
    attempts = GET_ATTEMPTS if method.upper() == "GET" else 1
    for attempt in range(1, attempts + 1):
        response = session.request(
            method,
            url,
            headers=headers,
            params=params,
            json=json_payload,
            timeout=30,
        )
        should_retry = (
            response.status_code in TRANSIENT_HTTP_STATUS_CODES
            and attempt < attempts
        )
        if not should_retry:
            break
        logger.warning(
            f"{url} returned HTTP {response.status_code}; retrying in "
            f"{GET_RETRY_DELAY_SECONDS} seconds "
            f"(attempt {attempt + 1}/{attempts})"
        )
        time.sleep(GET_RETRY_DELAY_SECONDS)

    if response.status_code >= 400:
        body = response.text.strip()
        raise RuntimeError(
            f"{url} returned HTTP {response.status_code}: {body[:500] or 'empty body'}"
        )
    try:
        payload = response.json()
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{url} returned invalid JSON") from exc
    if isinstance(payload, dict) and payload.get("errors"):
        raise RuntimeError(f"{url} returned errors: {payload['errors']}")
    return payload


def html_to_text(raw_html: str | None) -> str | None:
    if not raw_html:
        return None
    text = BeautifulSoup(raw_html, "html.parser").get_text(" ")
    text = text.replace("\ufeff", "")
    return " ".join(text.split())
