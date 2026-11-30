from __future__ import annotations

import os
from pathlib import Path

import pytest
import requests

from select_germane_articles import (
    GermaneDatabase,
    article_markdown,
    fetch_document,
    lineate_public_id,
    load_settings,
    rank_unseen,
)


CONFIG_PATH = Path(__file__).resolve().parents[1] / "config.json"


@pytest.fixture(scope="module")
def settings():
    return load_settings(CONFIG_PATH)


@pytest.fixture(scope="module")
def live_candidates(settings):
    service_role_key = os.environ.get("GERMANE_SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if not service_role_key:
        pytest.skip("GERMANE_SUPABASE_SERVICE_ROLE_KEY is required for live Germane tests")
    candidates = GermaneDatabase(settings, service_role_key, requests.Session()).candidates()
    if len(candidates) <= settings.batch_size:
        pytest.skip("The live Germane queue is too small to test skipping seen articles")
    return candidates


def ranking_key(candidate):
    return (candidate.view_score, -1 if candidate.rank_tag_score is None else candidate.rank_tag_score, candidate.imported_at)


def test_queue_is_read_past_the_per_request_row_cap(live_candidates) -> None:
    article_ids = [candidate.article_id for candidate in live_candidates]
    assert len(article_ids) == len(set(article_ids))


def test_seen_articles_are_skipped_and_the_rest_stay_in_alignment_order(settings, live_candidates) -> None:
    first_batch = rank_unseen(live_candidates, set())[: settings.batch_size]
    seen_article_ids = {candidate.article_id for candidate in first_batch}

    second_ranking = rank_unseen(live_candidates, seen_article_ids)

    assert len(second_ranking) == len(live_candidates) - len(seen_article_ids)
    assert not seen_article_ids & {candidate.article_id for candidate in second_ranking}
    keys = [ranking_key(candidate) for candidate in second_ranking]
    assert keys == sorted(keys, reverse=True)
    assert ranking_key(first_batch[-1]) >= ranking_key(second_ranking[0])


def test_top_candidate_text_comes_from_its_lineate_document(settings, live_candidates) -> None:
    top_candidate = rank_unseen(live_candidates, set())[0]

    document = fetch_document(requests.Session(), settings.supabase_url, top_candidate.lineate_url)
    markdown = article_markdown(top_candidate, settings.rank_tag, document)

    assert document["public_id"].lower() == lineate_public_id(top_candidate.lineate_url).lower()
    assert document["highlights_markdown"].strip() and document["full_markdown"].strip()
    assert top_candidate.lineate_url in markdown and document["highlights_markdown"] in markdown
