"""E2E tests for search API endpoints.

Note: The search endpoint uses SSE (EventSourceResponse). With TestClient,
we may not receive full SSE events, so we verify the response starts correctly.
"""
from unittest.mock import MagicMock, patch

import pytest

from tests.test_e2e.conftest import MockRequestContent


@pytest.mark.e2e
class TestSearchProvider:
    """GET /api/v1/search/provider"""

    def test_get_provider_list(self, authed_client):
        """GET /api/v1/search/provider returns list of strings."""
        client, mock_dl, token = authed_client

        resp = client.get("/api/v1/search/provider")
        assert resp.status_code == 200

        body = resp.json()
        assert isinstance(body, list)
        assert len(body) >= 1
        # Each provider should be a string
        for provider in body:
            assert isinstance(provider, str)
        # mikan should be available as default provider
        assert "mikan" in body


@pytest.mark.e2e
class TestSearchBangumi:
    """GET /api/v1/search/bangumi"""

    def test_search_returns_response(self, authed_client):
        """GET /api/v1/search/bangumi?keywords=test&site=mikan returns 200.

        module.services.search imports RequestContent directly, so it is not
        covered by conftest's RequestContent patches (which only cover
        rss_engine/analyser/title_parser). Without this patch the test hits
        the real mikan.ai network boundary (~1.3s). Mock it the same way
        conftest does, by returning MockRequestContent's fixture data.
        """
        client, mock_dl, token = authed_client

        mock_rc_class = MagicMock(return_value=MockRequestContent())
        with patch("module.services.search.RequestContent", mock_rc_class):
            resp = client.get(
                "/api/v1/search/bangumi",
                params={"keywords": "test", "site": "mikan"},
            )
        # SSE endpoint returns 200 with streaming content
        assert resp.status_code == 200

    def test_empty_keywords(self, authed_client):
        """GET /api/v1/search/bangumi?keywords= → 400."""
        client, mock_dl, token = authed_client

        resp = client.get(
            "/api/v1/search/bangumi",
            params={"keywords": "", "site": "mikan"},
        )
        assert resp.status_code == 400

    def test_unsupported_provider(self, authed_client):
        """GET /api/v1/search/bangumi?keywords=test&site=fakeprovider → 200.

        The search endpoint wraps search() in an EventSourceResponse. Since
        search() is an async generator, the ValueError for unsupported
        providers is only raised during streaming (iteration), not during
        response construction. The endpoint therefore returns 200 with an
        SSE stream rather than catching the ValueError synchronously.
        """
        client, mock_dl, token = authed_client

        resp = client.get(
            "/api/v1/search/bangumi",
            params={"keywords": "test", "site": "fakeprovider"},
        )
        assert resp.status_code == 200

    @patch("module.api.middleware.auth.VERSION", "3.0.0")
    def test_requires_auth(self, e2e_client):
        """GET /api/v1/search/bangumi without auth → 401."""
        client, mock_dl = e2e_client

        resp = client.get(
            "/api/v1/search/bangumi",
            params={"keywords": "test", "site": "mikan"},
        )
        assert resp.status_code == 401


@pytest.mark.e2e
def test_search_torrent_answers_from_the_fixtures_without_the_network(e2e_client, monkeypatch):
    """SearchTorrent subclasses RequestContent, so the collector's season
    search reads the fixtures only when SearchTorrent itself is patched."""
    import httpx

    from module.models import BangumiCandidate
    from module.searcher import SearchTorrent
    from module.services import search

    sent = []
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _t, request: sent.append(request))
    candidate = BangumiCandidate(
        official_title="葬送的芙莉莲", title_raw="Sousou no Frieren", group_name="ANi"
    )

    with SearchTorrent() as st:
        torrents = st.search_season(candidate)

    assert isinstance(st, MockRequestContent)
    assert search.SearchTorrent is SearchTorrent
    assert [t.name for t in torrents] and all("Sousou no Frieren" in t.name for t in torrents)
    assert sent == []
