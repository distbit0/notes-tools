#!/usr/bin/env python3
"""Pick the best-aligned unread Germane articles a job has not read yet, and save their Lineate text.

Alignment comes from the Germane view's own ranking (its tag gates plus liked/read adjustments).
That score saturates at 10 for most of the queue, so ties are broken by one tag's raw score
(for the insight search, `novelty`) and then by import time, newest first. Articles listed in the
seen file are skipped, and the articles saved by a run are appended to it, so every run reads
articles no earlier run has read.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Iterable
from urllib.parse import urlparse

import requests


PAGE_SIZE = 1000  # Germane's PostgREST returns at most 1000 rows per request.
LINEATE_PATH = re.compile(r"^/l/([A-Za-z0-9]{6,64})$")


@dataclass(frozen=True)
class GermaneSettings:
    supabase_url: str
    owner_user_id: str
    view_slug: str
    queue_filter: str
    rank_tag: str
    batch_size: int


@dataclass(frozen=True)
class Candidate:
    article_id: str
    title: str
    lineate_url: str
    view_score: float
    rank_tag_score: int | None
    imported_at: str


def load_settings(config_path: Path) -> GermaneSettings:
    raw = json.loads(config_path.read_text(encoding="utf-8")).get("germaneArticles")
    if not isinstance(raw, dict):
        raise ValueError("config.json must contain germaneArticles settings")
    settings = GermaneSettings(
        supabase_url=str(raw.get("supabaseUrl", "")).rstrip("/"),
        owner_user_id=str(raw.get("ownerUserId", "")),
        view_slug=str(raw.get("viewSlug", "")),
        queue_filter=str(raw.get("queueFilter", "")),
        rank_tag=str(raw.get("rankTag", "")),
        batch_size=raw.get("batchSize"),
    )
    if not all([settings.supabase_url, settings.owner_user_id, settings.view_slug, settings.queue_filter, settings.rank_tag]):
        raise ValueError("germaneArticles needs supabaseUrl, ownerUserId, viewSlug, queueFilter and rankTag")
    if not isinstance(settings.batch_size, int) or settings.batch_size < 1:
        raise ValueError("germaneArticles.batchSize must be a positive integer")
    return settings


def response_json(response: requests.Response, operation: str) -> Any:
    if not response.ok:
        raise RuntimeError(f"Germane {operation} failed with HTTP {response.status_code}: {response.text[:300]}")
    return response.json()


class GermaneDatabase:
    """Read-only access to Germane's Supabase REST API with the service-role key."""

    def __init__(self, settings: GermaneSettings, service_role_key: str, session: requests.Session):
        self.settings = settings
        self.session = session
        self.headers = {"apikey": service_role_key, "Authorization": f"Bearer {service_role_key}"}

    def rows(self, path: str, params: dict[str, str], body: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Fetch every row, paging past the per-request cap. `params` must include a stable `order`."""
        rows: list[dict[str, Any]] = []
        url = f"{self.settings.supabase_url}/rest/v1/{path}"
        while True:
            page_params = {**params, "limit": str(PAGE_SIZE), "offset": str(len(rows))}
            if body is None:
                response = self.session.get(url, headers=self.headers, params=page_params, timeout=60)
            else:
                response = self.session.post(url, headers=self.headers, params=page_params, json=body, timeout=180)
            page = response_json(response, path)
            rows.extend(page)
            if len(page) < PAGE_SIZE:
                return rows

    def single_id(self, table: str, filters: dict[str, str]) -> str:
        matches = self.rows(table, {"select": "id", "owner_id": f"eq.{self.settings.owner_user_id}", "order": "id", **filters})
        if len(matches) != 1:
            raise RuntimeError(f"Expected exactly one Germane {table} row matching {filters}, found {len(matches)}")
        return matches[0]["id"]

    def candidates(self) -> list[Candidate]:
        settings = self.settings
        owner_filter = f"eq.{settings.owner_user_id}"
        view_id = self.single_id("views", {"slug": f"eq.{settings.view_slug}"})
        rank_tag_id = self.single_id("tags", {"name": f"eq.{settings.rank_tag}", "kind": "eq.normal"})
        queue_rows = self.rows(
            "rpc/get_view_candidates",
            {"select": "article_id,title,lineate_url,weighted_score", "order": "article_id"},
            {"target_view_id": view_id, "target_owner_id": settings.owner_user_id, "queue_filter": settings.queue_filter},
        )
        rank_tag_scores = {
            row["article_id"]: row["score"]
            for row in self.rows("article_tag_scores", {
                "select": "article_id,score", "owner_id": owner_filter, "tag_id": f"eq.{rank_tag_id}",
                "status": "eq.scored", "order": "article_id",
            })
        }
        imported_at = {
            row["id"]: row["imported_at"]
            for row in self.rows("articles", {"select": "id,imported_at", "owner_id": owner_filter, "order": "id"})
        }
        return [
            Candidate(
                article_id=row["article_id"],
                title=row["title"],
                lineate_url=row["lineate_url"],
                view_score=float(row["weighted_score"]),
                rank_tag_score=rank_tag_scores.get(row["article_id"]),
                imported_at=imported_at[row["article_id"]],
            )
            for row in queue_rows
        ]


def rank_unseen(candidates: Iterable[Candidate], seen_article_ids: set[str]) -> list[Candidate]:
    """Unseen candidates, best first. An article without a rank-tag score sorts below every scored one."""
    return sorted(
        (candidate for candidate in candidates if candidate.article_id not in seen_article_ids),
        key=lambda candidate: (
            candidate.view_score,
            -1 if candidate.rank_tag_score is None else candidate.rank_tag_score,
            candidate.imported_at,
        ),
        reverse=True,
    )


def lineate_public_id(lineate_url: str) -> str:
    match = LINEATE_PATH.match(urlparse(lineate_url).path)
    if not match:
        raise ValueError(f"Not a Lineate document URL: {lineate_url}")
    return match.group(1)


def fetch_document(session: requests.Session, supabase_url: str, lineate_url: str) -> dict[str, Any]:
    """The Lineate document behind a germane.page/l/ URL, from Germane's public document API."""
    public_id = lineate_public_id(lineate_url)
    response = session.get(f"{supabase_url}/functions/v1/api/public/l/{public_id}", timeout=60)
    return response_json(response, f"document {public_id}")["document"]


def article_markdown(candidate: Candidate, rank_tag: str, document: dict[str, Any]) -> str:
    def section(heading: str, field: str) -> str:
        return f"## {heading}\n\n{document.get(field) or '(missing from Germane)'}"

    return "\n\n".join([
        f"# {document['title']}",
        f"Lineate: {candidate.lineate_url}  \nSource: {document['source_url']}  \n"
        f"Imported {candidate.imported_at[:10]}; view score {candidate.view_score:g}; {rank_tag} {candidate.rank_tag_score}",
        section("Highlights", "highlights_markdown"),
        section("Summary", "summary_markdown"),
        section("Full text", "full_markdown"),
    ]) + "\n"


def read_seen_article_ids(seen_file: Path) -> set[str]:
    return {line.split()[0] for line in seen_file.read_text(encoding="utf-8").splitlines() if line.strip()}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", type=Path, default=Path("notes/config.json"), help="Notes-tools config file.")
    parser.add_argument("--seen-file", type=Path, required=True, help="Existing file of article IDs already read; this run appends to it.")
    parser.add_argument("--out-dir", type=Path, required=True, help="Directory for one Markdown file per selected article.")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    settings = load_settings(args.config)
    service_role_key = os.environ.get("GERMANE_SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if not service_role_key:
        raise RuntimeError("GERMANE_SUPABASE_SERVICE_ROLE_KEY is not configured")
    if not args.seen_file.is_file():
        raise FileNotFoundError(f"Seen file {args.seen_file} does not exist; create it (it may be empty)")

    session = requests.Session()
    candidates = GermaneDatabase(settings, service_role_key, session).candidates()
    ranked = rank_unseen(candidates, read_seen_article_ids(args.seen_file))
    batch = ranked[: settings.batch_size]

    def fetch(candidate: Candidate) -> dict[str, Any] | Exception:
        try:
            return fetch_document(session, settings.supabase_url, candidate.lineate_url)
        except (requests.RequestException, RuntimeError, ValueError) as error:
            return error

    with ThreadPoolExecutor(max_workers=20) as pool:
        documents = list(pool.map(fetch, batch))

    args.out_dir.mkdir(parents=True, exist_ok=True)
    saved, failed = [], []
    for position, (candidate, document) in enumerate(zip(batch, documents), start=1):
        if isinstance(document, Exception):
            print(f"warning: could not read {candidate.lineate_url}: {document}", file=sys.stderr)
            failed.append({"title": candidate.title, "lineate_url": candidate.lineate_url, "error": str(document)})
            continue
        article_file = args.out_dir / f"{position:02d}-{lineate_public_id(candidate.lineate_url)}.md"
        article_file.write_text(article_markdown(candidate, settings.rank_tag, document), encoding="utf-8")
        saved.append((candidate, article_file))

    today = datetime.now().astimezone().date().isoformat()
    with args.seen_file.open("a", encoding="utf-8") as seen:
        seen.writelines(f"{candidate.article_id} {today} {candidate.lineate_url}\n" for candidate, _ in saved)

    print(json.dumps({
        "selected_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "view": settings.view_slug,
        "queue_filter": settings.queue_filter,
        "queue_size": len(candidates),
        "unseen_in_queue": len(ranked),
        "articles": [
            {
                "title": candidate.title,
                "lineate_url": candidate.lineate_url,
                "file": str(article_file),
                "view_score": candidate.view_score,
                settings.rank_tag: candidate.rank_tag_score,
                "imported_at": candidate.imported_at,
            }
            for candidate, article_file in saved
        ],
        "failed": failed,
    }, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
