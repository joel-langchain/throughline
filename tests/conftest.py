"""Shared test setup."""

import pytest

from throughline import site_ratings


class _NoRatings:
    """Stands in for the site rater: no model call, no ratings."""

    def invoke(self, messages):
        return site_ratings.SiteRatings(ratings=[])


@pytest.fixture(autouse=True)
def _no_site_rating_calls(monkeypatch, tmp_path):
    # A search in any test queues its sites for rating. Never call a model for
    # that, and never touch the real local ratings file.
    monkeypatch.setattr(site_ratings, "_rater_factory", _NoRatings)
    monkeypatch.setattr(site_ratings, "LOCAL_FILE", tmp_path / "site-ratings.json")
    site_ratings.start_run({})
    yield
    site_ratings.settle(timeout=5)
    site_ratings.start_run({})
