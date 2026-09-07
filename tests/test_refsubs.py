import asyncio
import datetime
import json
import time
from itertools import pairwise
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import respx

from impostarr import __version__
from impostarr.config import RefSubsConfig
from impostarr.maparr import MaparrUnavailable
from impostarr.refsubs import RefSubService
from tests.plugins.conftest import StubMaparr, maparr_episode, maparr_show

BASE_URL = "https://api.opensubtitles.com/api/v1"
EXPECTED_USER_AGENT = f"Impostarr/{__version__} (github.com/jhogendorn/impostarr)"

# The lookup is keyed by a maparr episode id and recovers the tvdb numbers
# OpenSubtitles wants from maparr's own documents, so every test drives it
# through a StubMaparr. Episode id `S * 1000 + E` is SxxEyy throughout, so a
# test naming `1002` is asking for S01E02 -- and the manual/cache paths it
# asserts (`.../123456/S01E02.srt`) are what the adapter derives from the
# documents below.


def make_cfg(tmp_path: Path, **overrides) -> RefSubsConfig:
    defaults = {
        "api_key": "test-api-key",
        "username": "user",
        "password": "pass",
        "daily_quota": 20,
        "cache_dir": str(tmp_path / "cache"),
        "manual_dir": str(tmp_path / "manual"),
        # Zeroed by default so unrelated tests aren't slowed by pacing;
        # pacing-specific tests below override with a small positive value.
        "min_request_interval_s": 0.0,
    }
    defaults.update(overrides)
    return RefSubsConfig(**defaults)


def make_maparr(
    *,
    tvdb: int | None = 123456,
    imdb: str | None = None,
    tmdb: int | None = None,
    title: str | None = None,
    episodes: list[dict] | None = None,
) -> StubMaparr:
    """A one-show StubMaparr whose episode ids are `season * 1000 +
    episode`. `tvdb=None` models a show maparr knows but has no tvdb
    mapping for."""
    alt: dict = {"sonarr": {"main": {"id": 1}}}
    if tvdb is not None:
        alt["tvdb"] = {"id": tvdb, "join": "spine"}
    if imdb is not None:
        alt["imdb"] = {"id": imdb, "join": "title"}
    if tmdb is not None:
        alt["tmdb"] = {"id": tmdb, "join": "title"}
    show = maparr_show(alt=alt, title=title)
    if episodes is None:
        episodes = [maparr_episode(1000 + n, 1, n) for n in range(1, 11)]
        episodes += [maparr_episode(5000 + n, 5, n) for n in range(1, 21)]
    return StubMaparr(show, episodes)


async def make_service(cfg: RefSubsConfig, maparr: StubMaparr | None = None, **maparr_kwargs) -> RefSubService:
    # follow_redirects mirrors production (see main.py): OpenSubtitles 301s
    # a search whose params aren't in canonical (alphabetical) order.
    http = httpx.AsyncClient(follow_redirects=True)
    return RefSubService(cfg, http, maparr or make_maparr(**maparr_kwargs))


def write_srt(path: Path, text: str = "1\n00:00:00,000 --> 00:00:01,000\nhi\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


@respx.mock
async def test_manual_dir_takes_precedence_over_cache(tmp_path):
    cfg = make_cfg(tmp_path)
    manual_path = Path(cfg.manual_dir) / "123456" / "S01E02.srt"
    cache_path = Path(cfg.cache_dir) / "v2" / "123456" / "S01E02.srt"
    write_srt(manual_path, "manual content")
    write_srt(cache_path, "cache content")

    service = await make_service(cfg)
    result = await service.get(1002)

    assert result == manual_path
    assert result.read_text() == "manual content"
    assert len(respx.calls) == 0


@respx.mock
async def test_cache_hit_skips_network(tmp_path):
    cfg = make_cfg(tmp_path)
    cache_path = Path(cfg.cache_dir) / "v2" / "123456" / "S01E02.en.srt"
    write_srt(cache_path, "cache content")

    service = await make_service(cfg)
    result = await service.get(1002)

    assert result == cache_path
    assert result.read_text() == "cache content"
    assert len(respx.calls) == 0


@respx.mock
async def test_show_without_tvdb_mapping_returns_none_with_no_http_calls(tmp_path):
    """OpenSubtitles search and the v2 cache are tvdb-keyed, so a show
    maparr has no `alt.tvdb` entry for is simply unservable by this
    generation of the lookup -- logged and None, never raised."""
    cfg = make_cfg(tmp_path)
    service = await make_service(cfg, tvdb=None, imdb="tt1234567")

    result = await service.get(1002)

    assert result is None
    assert len(respx.calls) == 0


@respx.mock
async def test_api_success_path_caches_file_and_increments_quota(tmp_path):
    cfg = make_cfg(tmp_path)
    login_route = respx.post(f"{BASE_URL}/login").mock(
        return_value=httpx.Response(200, json={"token": "jwt-token"})
    )
    search_route = respx.get(f"{BASE_URL}/subtitles").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "attributes": {
                            "download_count": 10,
                            "language": "en",
                            "files": [{"file_id": 111}],
                        }
                    },
                    {
                        "attributes": {
                            "download_count": 500,
                            "language": "en",
                            "files": [{"file_id": 222}],
                        }
                    },
                ]
            },
        )
    )
    download_route = respx.post(f"{BASE_URL}/download").mock(
        return_value=httpx.Response(
            200, json={"link": "https://dl.opensubtitles.com/sub/222.srt", "remaining": 19}
        )
    )
    file_route = respx.get("https://dl.opensubtitles.com/sub/222.srt").mock(
        return_value=httpx.Response(200, text="1\n00:00:00,000 --> 00:00:01,000\nhello\n")
    )

    service = await make_service(cfg)
    result = await service.get(1002)

    expected_path = Path(cfg.cache_dir) / "v2" / "123456" / "S01E02.en.srt"
    assert result == expected_path
    assert result.read_text() == "1\n00:00:00,000 --> 00:00:01,000\nhello\n"

    assert login_route.called
    assert search_route.called
    assert download_route.called
    assert file_route.called
    # best (highest download_count) file id chosen
    sent_download = json.loads(download_route.calls.last.request.content)
    assert sent_download == {"file_id": 222}
    assert login_route.calls.last.request.headers["Api-Key"] == "test-api-key"
    assert search_route.calls.last.request.headers["Authorization"] == "Bearer jwt-token"
    assert search_route.calls.last.request.url.params["parent_tvdb_id"] == "123456"
    assert search_route.calls.last.request.url.params["season_number"] == "1"
    assert search_route.calls.last.request.url.params["episode_number"] == "2"
    assert search_route.calls.last.request.url.params["languages"] == "en"

    quota_data = json.loads((Path(cfg.cache_dir) / "quota.json").read_text())
    assert quota_data["count"] == 1


@respx.mock
async def test_quota_exhausted_returns_none_with_no_http_calls(tmp_path):
    cfg = make_cfg(tmp_path)
    quota_path = Path(cfg.cache_dir) / "quota.json"
    quota_path.parent.mkdir(parents=True, exist_ok=True)
    today = datetime.datetime.now(datetime.UTC).date().isoformat()
    quota_path.write_text(json.dumps({"date": today, "count": cfg.daily_quota}))

    service = await make_service(cfg)
    result = await service.get(1002)

    assert result is None
    assert len(respx.calls) == 0


@respx.mock
async def test_quota_resets_on_date_rollover_and_api_proceeds(tmp_path):
    cfg = make_cfg(tmp_path)
    quota_path = Path(cfg.cache_dir) / "quota.json"
    quota_path.parent.mkdir(parents=True, exist_ok=True)
    yesterday = (datetime.datetime.now(datetime.UTC).date() - datetime.timedelta(days=1)).isoformat()
    quota_path.write_text(json.dumps({"date": yesterday, "count": cfg.daily_quota}))

    respx.post(f"{BASE_URL}/login").mock(return_value=httpx.Response(200, json={"token": "jwt"}))
    respx.get(f"{BASE_URL}/subtitles").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {"attributes": {"download_count": 5, "language": "en", "files": [{"file_id": 1}]}}
                ]
            },
        )
    )
    respx.post(f"{BASE_URL}/download").mock(
        return_value=httpx.Response(200, json={"link": "https://dl.opensubtitles.com/sub/1.srt"})
    )
    respx.get("https://dl.opensubtitles.com/sub/1.srt").mock(
        return_value=httpx.Response(200, text="content")
    )

    service = await make_service(cfg)
    result = await service.get(1002)

    assert result is not None
    quota_data = json.loads(quota_path.read_text())
    assert quota_data["count"] == 1
    today = datetime.datetime.now(datetime.UTC).date().isoformat()
    assert quota_data["date"] == today


@respx.mock
async def test_search_5xx_returns_none_without_crash(tmp_path):
    cfg = make_cfg(tmp_path)
    respx.post(f"{BASE_URL}/login").mock(return_value=httpx.Response(200, json={"token": "jwt"}))
    respx.get(f"{BASE_URL}/subtitles").mock(return_value=httpx.Response(500, text="boom"))

    service = await make_service(cfg)
    result = await service.get(1002)

    assert result is None
    assert not (Path(cfg.cache_dir) / "v2" / "123456" / "S01E02.en.srt").exists()


@respx.mock
async def test_login_401_then_relogin_once_succeeds(tmp_path):
    cfg = make_cfg(tmp_path)
    login_route = respx.post(f"{BASE_URL}/login").mock(
        side_effect=[
            httpx.Response(200, json={"token": "stale-token"}),
            httpx.Response(200, json={"token": "fresh-token"}),
        ]
    )
    search_route = respx.get(f"{BASE_URL}/subtitles").mock(
        side_effect=[
            httpx.Response(401, json={"message": "expired"}),
            httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "attributes": {
                                "download_count": 5,
                                "language": "en",
                                "files": [{"file_id": 1}],
                            }
                        }
                    ]
                },
            ),
        ]
    )
    respx.post(f"{BASE_URL}/download").mock(
        return_value=httpx.Response(200, json={"link": "https://dl.opensubtitles.com/sub/1.srt"})
    )
    respx.get("https://dl.opensubtitles.com/sub/1.srt").mock(
        return_value=httpx.Response(200, text="content")
    )

    service = await make_service(cfg)
    result = await service.get(1002)

    assert result is not None
    assert login_route.call_count == 2
    assert search_route.call_count == 2
    assert search_route.calls[0].request.headers["Authorization"] == "Bearer stale-token"
    assert search_route.calls[1].request.headers["Authorization"] == "Bearer fresh-token"


@respx.mock
async def test_concurrent_get_calls_respect_quota_reservation(tmp_path):
    # One slot left in the quota; two concurrent get() calls (different
    # episodes, same service instance) race for it. The reservation lock
    # must ensure exactly one wins the slot rather than both passing the
    # check before either writes the increment.
    cfg = make_cfg(tmp_path, daily_quota=5)
    quota_path = Path(cfg.cache_dir) / "quota.json"
    quota_path.parent.mkdir(parents=True, exist_ok=True)
    today = datetime.datetime.now(datetime.UTC).date().isoformat()
    quota_path.write_text(json.dumps({"date": today, "count": cfg.daily_quota - 1}))

    respx.post(f"{BASE_URL}/login").mock(return_value=httpx.Response(200, json={"token": "jwt"}))
    respx.get(f"{BASE_URL}/subtitles").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "attributes": {
                            "download_count": 5,
                            "language": "en",
                            "files": [{"file_id": 1}],
                        }
                    }
                ]
            },
        )
    )
    respx.post(f"{BASE_URL}/download").mock(
        return_value=httpx.Response(200, json={"link": "https://dl.opensubtitles.com/sub/1.srt"})
    )
    respx.get("https://dl.opensubtitles.com/sub/1.srt").mock(
        return_value=httpx.Response(200, text="content")
    )

    service = await make_service(cfg)
    results = await asyncio.gather(
        service.get(1001),
        service.get(1002),
    )

    successes = [r for r in results if r is not None]
    failures = [r for r in results if r is None]
    assert len(successes) == 1
    assert len(failures) == 1

    quota_data = json.loads(quota_path.read_text())
    assert quota_data["count"] == cfg.daily_quota


@respx.mock
async def test_user_agent_header_sent_on_every_opensubtitles_request(tmp_path):
    # OpenSubtitles' gateway (kong) 403s requests with no identifying
    # User-Agent (`kong-user-agent-block`) -- every request, including the
    # off-API CDN link fetch, must carry it.
    cfg = make_cfg(tmp_path)
    login_route = respx.post(f"{BASE_URL}/login").mock(
        return_value=httpx.Response(200, json={"token": "jwt"})
    )
    search_route = respx.get(f"{BASE_URL}/subtitles").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {"attributes": {"download_count": 5, "language": "en", "files": [{"file_id": 1}]}}
                ]
            },
        )
    )
    download_route = respx.post(f"{BASE_URL}/download").mock(
        return_value=httpx.Response(200, json={"link": "https://dl.opensubtitles.com/sub/1.srt"})
    )
    file_route = respx.get("https://dl.opensubtitles.com/sub/1.srt").mock(
        return_value=httpx.Response(200, text="content")
    )

    service = await make_service(cfg)
    result = await service.get(1002)

    assert result is not None
    assert login_route.calls.last.request.headers["User-Agent"] == EXPECTED_USER_AGENT
    assert search_route.calls.last.request.headers["User-Agent"] == EXPECTED_USER_AGENT
    assert download_route.calls.last.request.headers["User-Agent"] == EXPECTED_USER_AGENT
    assert file_route.calls.last.request.headers["User-Agent"] == EXPECTED_USER_AGENT


# -- login single-flight / 429 backoff ----------------------------------


@respx.mock
async def test_concurrent_get_calls_share_a_single_login(tmp_path):
    # whisper-subs gathers up to ~7 refsubs.get() concurrently. Before the
    # fix, each independently saw `_token is None` and POSTed /login,
    # triggering OpenSubtitles' "1 req/sec per IP" login rate limit.
    cfg = make_cfg(tmp_path, daily_quota=20)

    async def _slow_login(request: httpx.Request) -> httpx.Response:
        # A real suspend point, so all 7 concurrent get() calls reach the
        # "_token is None" check before any single login completes --
        # otherwise the mock resolves too fast to ever exercise the race.
        await asyncio.sleep(0.01)
        return httpx.Response(200, json={"token": "jwt"})

    login_route = respx.post(f"{BASE_URL}/login").mock(side_effect=_slow_login)
    respx.get(f"{BASE_URL}/subtitles").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {"attributes": {"download_count": 5, "language": "en", "files": [{"file_id": 1}]}}
                ]
            },
        )
    )
    respx.post(f"{BASE_URL}/download").mock(
        return_value=httpx.Response(200, json={"link": "https://dl.opensubtitles.com/sub/1.srt"})
    )
    respx.get("https://dl.opensubtitles.com/sub/1.srt").mock(
        return_value=httpx.Response(200, text="content")
    )

    service = await make_service(cfg)
    results = await asyncio.gather(
        *(service.get(1000 + ep) for ep in range(1, 8))
    )

    assert all(r is not None for r in results)
    assert login_route.call_count == 1


async def _no_sleep(*args, **kwargs) -> None:
    return None


@respx.mock
async def test_login_429_backs_off_and_retries_once_then_succeeds(tmp_path, monkeypatch):
    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    cfg = make_cfg(tmp_path)
    login_route = respx.post(f"{BASE_URL}/login").mock(
        side_effect=[
            httpx.Response(429, json={"message": "Login rate limit exceeded: 1 req/sec per IP"}),
            httpx.Response(200, json={"token": "jwt"}),
        ]
    )
    respx.get(f"{BASE_URL}/subtitles").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {"attributes": {"download_count": 5, "language": "en", "files": [{"file_id": 1}]}}
                ]
            },
        )
    )
    respx.post(f"{BASE_URL}/download").mock(
        return_value=httpx.Response(200, json={"link": "https://dl.opensubtitles.com/sub/1.srt"})
    )
    respx.get("https://dl.opensubtitles.com/sub/1.srt").mock(
        return_value=httpx.Response(200, text="content")
    )

    service = await make_service(cfg)
    result = await service.get(1002)

    assert result is not None
    assert login_route.call_count == 2
    assert len(sleep_calls) == 1
    assert sleep_calls[0] >= 1.1


@respx.mock
async def test_login_429_twice_gives_up_cleanly(tmp_path, monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    cfg = make_cfg(tmp_path)
    login_route = respx.post(f"{BASE_URL}/login").mock(
        return_value=httpx.Response(429, json={"message": "Login rate limit exceeded"})
    )
    search_route = respx.get(f"{BASE_URL}/subtitles").mock(
        return_value=httpx.Response(200, json={"data": []})
    )

    service = await make_service(cfg)
    result = await service.get(1002)

    assert result is None
    assert login_route.call_count == 2
    assert search_route.call_count == 0


# -- canonical params / redirects / imdb-first fallback chain -----------


def _mock_search_hit(file_id: int = 1, download_count: int = 5) -> dict:
    return {
        "data": [
            {"attributes": {"download_count": download_count, "language": "en", "files": [{"file_id": file_id}]}}
        ]
    }


def _mock_download_and_file(file_id_link: str = "https://dl.opensubtitles.com/sub/1.srt") -> None:
    respx.post(f"{BASE_URL}/download").mock(return_value=httpx.Response(200, json={"link": file_id_link}))
    respx.get(file_id_link).mock(return_value=httpx.Response(200, text="content"))


@respx.mock
async def test_search_params_sent_in_alphabetical_key_order(tmp_path):
    # OpenSubtitles treats alphabetical key order as canonical; any other
    # order gets 301-redirected (see test_search_follows_redirects below).
    cfg = make_cfg(tmp_path)
    respx.post(f"{BASE_URL}/login").mock(return_value=httpx.Response(200, json={"token": "jwt"}))
    search_route = respx.get(f"{BASE_URL}/subtitles").mock(return_value=httpx.Response(200, json={"data": []}))

    service = await make_service(cfg)
    await service.get(1002)

    sent_keys = list(search_route.calls.last.request.url.params.keys())
    assert sent_keys == sorted(sent_keys)


@respx.mock
async def test_search_follows_redirects_instead_of_raising(tmp_path):
    # Non-alphabetical param order previously got a 301 text/html redirect
    # our client didn't follow -> `response.json()` on the empty redirect
    # body raised JSONDecodeError, caught by get()'s broad except and
    # logged as "reference subtitle fetch failed unexpectedly" (exactly
    # the production symptom). A client with follow_redirects=True
    # resolves this without any special-casing in refsubs.py.
    cfg = make_cfg(tmp_path)
    respx.post(f"{BASE_URL}/login").mock(return_value=httpx.Response(200, json={"token": "jwt"}))
    respx.get(f"{BASE_URL}/subtitles").mock(
        return_value=httpx.Response(301, headers={"Location": f"{BASE_URL}/subtitles-canonical"})
    )
    respx.get(f"{BASE_URL}/subtitles-canonical").mock(return_value=httpx.Response(200, json=_mock_search_hit()))
    _mock_download_and_file()

    service = await make_service(cfg)
    result = await service.get(1002)

    assert result is not None


async def test_search_without_redirect_following_swallows_json_decode_error(tmp_path):
    # Proves the bug this fixes: a client that does NOT follow redirects
    # sees the bare 301 body, response.json() raises, and get() swallows
    # it via its broad except -- returning None rather than propagating.
    with respx.mock:
        cfg = make_cfg(tmp_path)
        respx.post(f"{BASE_URL}/login").mock(return_value=httpx.Response(200, json={"token": "jwt"}))
        respx.get(f"{BASE_URL}/subtitles").mock(
            return_value=httpx.Response(301, headers={"Location": f"{BASE_URL}/subtitles-canonical"})
        )
        respx.get(f"{BASE_URL}/subtitles-canonical").mock(return_value=httpx.Response(200, json=_mock_search_hit()))
        _mock_download_and_file()

        http = httpx.AsyncClient(follow_redirects=False)
        service = RefSubService(cfg, http, make_maparr())
        result = await service.get(1002)

        assert result is None


@respx.mock
async def test_search_imdb_success_short_circuits_tvdb_and_query(tmp_path):
    cfg = make_cfg(tmp_path)
    respx.post(f"{BASE_URL}/login").mock(return_value=httpx.Response(200, json={"token": "jwt"}))
    search_route = respx.get(f"{BASE_URL}/subtitles").mock(return_value=httpx.Response(200, json=_mock_search_hit()))
    _mock_download_and_file()

    service = await make_service(cfg, imdb="tt1086788", title="No Heroics")
    result = await service.get(1002
    )

    assert result is not None
    assert search_route.call_count == 1
    sent_params = search_route.calls.last.request.url.params
    assert sent_params["parent_imdb_id"] == "1086788"
    assert "parent_tvdb_id" not in sent_params
    assert "query" not in sent_params


@respx.mock
async def test_search_imdb_400_falls_back_to_tvdb(tmp_path):
    cfg = make_cfg(tmp_path)
    respx.post(f"{BASE_URL}/login").mock(return_value=httpx.Response(200, json={"token": "jwt"}))
    search_route = respx.get(f"{BASE_URL}/subtitles").mock(
        side_effect=[
            httpx.Response(400, json={"errors": ["Not enough parameters"]}),
            httpx.Response(200, json=_mock_search_hit()),
        ]
    )
    _mock_download_and_file()

    service = await make_service(cfg, imdb="tt1086788", title="No Heroics")
    result = await service.get(1002
    )

    assert result is not None
    assert search_route.call_count == 2
    assert search_route.calls[0].request.url.params["parent_imdb_id"] == "1086788"
    assert search_route.calls[1].request.url.params["parent_tvdb_id"] == "123456"


@respx.mock
async def test_search_imdb_and_tvdb_dead_falls_back_to_query(tmp_path):
    cfg = make_cfg(tmp_path)
    respx.post(f"{BASE_URL}/login").mock(return_value=httpx.Response(200, json={"token": "jwt"}))
    search_route = respx.get(f"{BASE_URL}/subtitles").mock(
        side_effect=[
            httpx.Response(400, json={"errors": ["Not enough parameters"]}),
            httpx.Response(400, json={"errors": ["Not enough parameters"]}),
            httpx.Response(200, json=_mock_search_hit()),
        ]
    )
    _mock_download_and_file()

    service = await make_service(cfg, imdb="tt1086788", title="No Heroics")
    result = await service.get(1002
    )

    assert result is not None
    assert search_route.call_count == 3
    assert search_route.calls[2].request.url.params["query"] == "No Heroics"


@respx.mock
async def test_search_no_imdb_no_title_uses_tvdb_only(tmp_path):
    # Existing tvdb-only contract (no imdb/title in series_ext_ids) must
    # keep working unchanged.
    cfg = make_cfg(tmp_path)
    respx.post(f"{BASE_URL}/login").mock(return_value=httpx.Response(200, json={"token": "jwt"}))
    search_route = respx.get(f"{BASE_URL}/subtitles").mock(return_value=httpx.Response(200, json=_mock_search_hit()))
    _mock_download_and_file()

    service = await make_service(cfg)
    result = await service.get(1002)

    assert result is not None
    assert search_route.call_count == 1
    assert search_route.calls.last.request.url.params["parent_tvdb_id"] == "123456"


@respx.mock
async def test_search_all_strategies_exhausted_returns_none(tmp_path):
    cfg = make_cfg(tmp_path)
    respx.post(f"{BASE_URL}/login").mock(return_value=httpx.Response(200, json={"token": "jwt"}))
    respx.get(f"{BASE_URL}/subtitles").mock(return_value=httpx.Response(200, json={"data": []}))

    service = await make_service(cfg, imdb="tt1086788", title="No Heroics")
    result = await service.get(1002
    )

    assert result is None


# -- global request pacing -----------------------------------------------


@respx.mock
async def test_concurrent_get_calls_serialize_api_requests(tmp_path):
    # ~6-7 whisper-subs get() calls used to stampede search/download with
    # no coordination at all -- only one OpenSubtitles API call (login,
    # search, or download) may be in flight at a time.
    cfg = make_cfg(tmp_path, daily_quota=20)
    concurrent = 0
    high_water = 0

    async def _tracked(request: httpx.Request) -> httpx.Response:
        nonlocal concurrent, high_water
        concurrent += 1
        high_water = max(high_water, concurrent)
        await asyncio.sleep(0.01)  # real suspend point so overlap is possible if unserialized
        concurrent -= 1
        if request.url.path.endswith("/login"):
            return httpx.Response(200, json={"token": "jwt"})
        if request.url.path.endswith("/subtitles"):
            return httpx.Response(200, json=_mock_search_hit())
        return httpx.Response(200, json={"link": "https://dl.opensubtitles.com/sub/1.srt"})

    respx.post(f"{BASE_URL}/login").mock(side_effect=_tracked)
    respx.get(f"{BASE_URL}/subtitles").mock(side_effect=_tracked)
    respx.post(f"{BASE_URL}/download").mock(side_effect=_tracked)
    respx.get("https://dl.opensubtitles.com/sub/1.srt").mock(return_value=httpx.Response(200, text="content"))

    service = await make_service(cfg)
    results = await asyncio.gather(
        *(service.get(1000 + ep) for ep in range(1, 6))
    )

    assert all(r is not None for r in results)
    assert high_water == 1


@respx.mock
async def test_min_request_interval_enforced_between_successive_requests(tmp_path):
    interval = 0.05
    cfg = make_cfg(tmp_path, daily_quota=20, min_request_interval_s=interval)
    timestamps: list[float] = []

    async def _timestamped(request: httpx.Request) -> httpx.Response:
        timestamps.append(time.monotonic())
        if request.url.path.endswith("/login"):
            return httpx.Response(200, json={"token": "jwt"})
        if request.url.path.endswith("/subtitles"):
            return httpx.Response(200, json=_mock_search_hit())
        return httpx.Response(200, json={"link": "https://dl.opensubtitles.com/sub/1.srt"})

    respx.post(f"{BASE_URL}/login").mock(side_effect=_timestamped)
    respx.get(f"{BASE_URL}/subtitles").mock(side_effect=_timestamped)
    respx.post(f"{BASE_URL}/download").mock(side_effect=_timestamped)
    respx.get("https://dl.opensubtitles.com/sub/1.srt").mock(return_value=httpx.Response(200, text="content"))

    service = await make_service(cfg)
    results = await asyncio.gather(
        *(service.get(1000 + ep) for ep in range(1, 3))
    )

    assert all(r is not None for r in results)
    # 1 login (single-flighted) + 2 search + 2 download = 5 paced calls.
    assert len(timestamps) == 5
    gaps = [b - a for a, b in pairwise(timestamps)]
    assert all(gap >= interval * 0.9 for gap in gaps)


@respx.mock
async def test_download_429_then_success_retries_once(tmp_path):
    cfg = make_cfg(tmp_path)
    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    respx.post(f"{BASE_URL}/login").mock(return_value=httpx.Response(200, json={"token": "jwt"}))
    respx.get(f"{BASE_URL}/subtitles").mock(return_value=httpx.Response(200, json=_mock_search_hit()))
    download_route = respx.post(f"{BASE_URL}/download").mock(
        side_effect=[
            httpx.Response(429, json={"message": "Too Many Requests"}),
            httpx.Response(200, json={"link": "https://dl.opensubtitles.com/sub/1.srt"}),
        ]
    )
    respx.get("https://dl.opensubtitles.com/sub/1.srt").mock(return_value=httpx.Response(200, text="content"))

    with patch("asyncio.sleep", side_effect=fake_sleep):
        service = await make_service(cfg)
        result = await service.get(1002)

    assert result is not None
    assert download_route.call_count == 2
    assert 2.0 in sleep_calls


@respx.mock
async def test_download_429_twice_gives_up_cleanly_and_releases_quota(tmp_path):
    cfg = make_cfg(tmp_path)
    quota_path = Path(cfg.cache_dir) / "quota.json"

    respx.post(f"{BASE_URL}/login").mock(return_value=httpx.Response(200, json={"token": "jwt"}))
    respx.get(f"{BASE_URL}/subtitles").mock(return_value=httpx.Response(200, json=_mock_search_hit()))
    download_route = respx.post(f"{BASE_URL}/download").mock(
        return_value=httpx.Response(429, json={"message": "Too Many Requests"})
    )

    with patch("asyncio.sleep", new=_no_sleep):
        service = await make_service(cfg)
        result = await service.get(1002)

    assert result is None
    assert download_route.call_count == 2
    quota_data = json.loads(quota_path.read_text())
    assert quota_data["count"] == 0


@respx.mock
async def test_search_429_then_success_retries_once(tmp_path):
    cfg = make_cfg(tmp_path)
    search_route = respx.get(f"{BASE_URL}/subtitles").mock(
        side_effect=[
            httpx.Response(429, json={"message": "Too Many Requests"}),
            httpx.Response(200, json=_mock_search_hit()),
        ]
    )
    respx.post(f"{BASE_URL}/login").mock(return_value=httpx.Response(200, json={"token": "jwt"}))
    _mock_download_and_file()

    with patch("asyncio.sleep", new=_no_sleep):
        service = await make_service(cfg)
        result = await service.get(1002)

    assert result is not None
    assert search_route.call_count == 2


# -- language-aware fetching ---------------------------------------------


@respx.mock
async def test_language_arg_tried_first_in_search_params(tmp_path):
    cfg = make_cfg(tmp_path)  # default languages=["en"]
    respx.post(f"{BASE_URL}/login").mock(return_value=httpx.Response(200, json={"token": "jwt"}))
    search_route = respx.get(f"{BASE_URL}/subtitles").mock(return_value=httpx.Response(200, json=_mock_search_hit()))
    _mock_download_and_file()

    service = await make_service(cfg)
    result = await service.get(1002, language="ja")

    assert result is not None
    assert search_route.calls.last.request.url.params["languages"] == "ja"


@respx.mock
async def test_language_arg_falls_back_to_configured_languages_on_miss(tmp_path):
    # Requested language ("ja") comes back empty from every search
    # strategy (imdb/tvdb/query all live here since series_ext_ids has
    # none of imdb/title -- only tvdb, so just one strategy per language);
    # falls back to the configured "en".
    cfg = make_cfg(tmp_path, languages=["en"])
    respx.post(f"{BASE_URL}/login").mock(return_value=httpx.Response(200, json={"token": "jwt"}))
    search_route = respx.get(f"{BASE_URL}/subtitles").mock(
        side_effect=[
            httpx.Response(200, json={"data": []}),  # ja: tvdb strategy, no hits
            httpx.Response(200, json=_mock_search_hit()),  # en: tvdb strategy, hit
        ]
    )
    _mock_download_and_file()

    service = await make_service(cfg)
    result = await service.get(1002, language="ja")

    assert result is not None
    assert search_route.call_count == 2
    assert search_route.calls[0].request.url.params["languages"] == "ja"
    assert search_route.calls[1].request.url.params["languages"] == "en"


@respx.mock
async def test_language_arg_deduped_against_configured_languages(tmp_path):
    # language="en" is already the sole configured fallback -- must not be
    # tried twice.
    cfg = make_cfg(tmp_path, languages=["en"])
    respx.post(f"{BASE_URL}/login").mock(return_value=httpx.Response(200, json={"token": "jwt"}))
    search_route = respx.get(f"{BASE_URL}/subtitles").mock(return_value=httpx.Response(200, json={"data": []}))

    service = await make_service(cfg)
    result = await service.get(1002, language="en")

    assert result is None
    assert search_route.call_count == 1


@respx.mock
async def test_no_language_arg_uses_configured_languages_order(tmp_path):
    cfg = make_cfg(tmp_path, languages=["ja", "en"])
    respx.post(f"{BASE_URL}/login").mock(return_value=httpx.Response(200, json={"token": "jwt"}))
    search_route = respx.get(f"{BASE_URL}/subtitles").mock(
        side_effect=[
            httpx.Response(200, json={"data": []}),
            httpx.Response(200, json=_mock_search_hit()),
        ]
    )
    _mock_download_and_file()

    service = await make_service(cfg)
    result = await service.get(1002)

    assert result is not None
    assert search_route.calls[0].request.url.params["languages"] == "ja"
    assert search_route.calls[1].request.url.params["languages"] == "en"


@respx.mock
async def test_cache_path_is_language_scoped(tmp_path):
    cfg = make_cfg(tmp_path)
    respx.post(f"{BASE_URL}/login").mock(return_value=httpx.Response(200, json={"token": "jwt"}))
    respx.get(f"{BASE_URL}/subtitles").mock(return_value=httpx.Response(200, json=_mock_search_hit()))
    _mock_download_and_file()

    service = await make_service(cfg)
    result = await service.get(1002, language="ja")

    assert result == Path(cfg.cache_dir) / "v2" / "123456" / "S01E02.ja.srt"


@respx.mock
async def test_cache_hit_for_one_language_does_not_serve_another(tmp_path):
    cfg = make_cfg(tmp_path, languages=["en"])
    en_cache = Path(cfg.cache_dir) / "v2" / "123456" / "S01E02.en.srt"
    write_srt(en_cache, "english cache content")
    respx.post(f"{BASE_URL}/login").mock(return_value=httpx.Response(200, json={"token": "jwt"}))
    respx.get(f"{BASE_URL}/subtitles").mock(return_value=httpx.Response(200, json=_mock_search_hit()))
    _mock_download_and_file()

    service = await make_service(cfg)
    result = await service.get(1002, language="ja")

    # ja isn't cached -- must go to the API for ja, not silently return
    # the en cache entry.
    assert result == Path(cfg.cache_dir) / "v2" / "123456" / "S01E02.ja.srt"
    assert respx.calls.call_count > 0


@respx.mock
async def test_manual_dir_prefers_language_suffixed_over_legacy(tmp_path):
    cfg = make_cfg(tmp_path)
    suffixed = Path(cfg.manual_dir) / "123456" / "S01E02.en.srt"
    legacy = Path(cfg.manual_dir) / "123456" / "S01E02.srt"
    write_srt(suffixed, "suffixed content")
    write_srt(legacy, "legacy content")

    service = await make_service(cfg)
    result = await service.get(1002, language="en")

    assert result == suffixed
    assert result.read_text() == "suffixed content"
    assert len(respx.calls) == 0


@respx.mock
async def test_manual_dir_falls_back_to_legacy_unsuffixed_name(tmp_path):
    cfg = make_cfg(tmp_path)
    legacy = Path(cfg.manual_dir) / "123456" / "S01E02.srt"
    write_srt(legacy, "legacy content")

    service = await make_service(cfg)
    result = await service.get(1002, language="ja")

    assert result == legacy
    assert result.read_text() == "legacy content"
    assert len(respx.calls) == 0


# -- quota_status ---------------------------------------------------------


async def test_quota_status_none_without_cache_dir(tmp_path):
    cfg = make_cfg(tmp_path, cache_dir=None)
    service = await make_service(cfg)

    assert service.quota_status() is None


async def test_quota_status_zero_used_when_no_quota_file_yet(tmp_path):
    cfg = make_cfg(tmp_path, daily_quota=20)
    service = await make_service(cfg)

    assert service.quota_status() == {"used": 0, "limit": 20}


async def test_quota_status_reflects_current_usage(tmp_path):
    cfg = make_cfg(tmp_path, daily_quota=20)
    quota_path = Path(cfg.cache_dir) / "quota.json"
    quota_path.parent.mkdir(parents=True, exist_ok=True)
    today = datetime.datetime.now(datetime.UTC).date().isoformat()
    quota_path.write_text(json.dumps({"date": today, "count": 7}))
    service = await make_service(cfg)

    assert service.quota_status() == {"used": 7, "limit": 20}


async def test_quota_status_resets_on_stale_date(tmp_path):
    cfg = make_cfg(tmp_path, daily_quota=20)
    quota_path = Path(cfg.cache_dir) / "quota.json"
    quota_path.parent.mkdir(parents=True, exist_ok=True)
    yesterday = (datetime.datetime.now(datetime.UTC).date() - datetime.timedelta(days=1)).isoformat()
    quota_path.write_text(json.dumps({"date": yesterday, "count": 15}))
    service = await make_service(cfg)

    assert service.quota_status() == {"used": 0, "limit": 20}


# -- episode-title verification of search results -----------------------
#
# Shapes mirror a live /subtitles response for American Dad S05E16
# (2026-09-02, docs/integrations.md): one bucket mixes uploads whose
# release/file_name names the requested episode ("Delorean Story-An"),
# uploads provably for a DIFFERENT episode ("Bully for Steve" -- scene
# numbering filed under TVDB-style numbers), and untitled scene releases.
# `feature_details` said "Delorean Story-An" on every one of them, which is
# why selection must verify against release + file_name, never
# feature_details.


def _result(release: str, file_name: str, file_id: int, download_count: int) -> dict:
    return {
        "attributes": {
            "download_count": download_count,
            "language": "en",
            "release": release,
            "files": [{"file_id": file_id, "file_name": file_name}],
        }
    }


_TITLE_KWARGS = {
    "episode_title": "Delorean Story-An",
    "series_episode_titles": ["Delorean Story-An", "Bully for Steve", "Pilot"],
}


def _mock_login() -> None:
    respx.post(f"{BASE_URL}/login").mock(return_value=httpx.Response(200, json={"token": "jwt"}))


@respx.mock
async def test_search_prefers_title_verified_result_over_higher_downloads(tmp_path):
    cfg = make_cfg(tmp_path)
    _mock_login()
    respx.get(f"{BASE_URL}/subtitles").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    _result("American Dad.S05E16.HDTV.XviD.LOL", "untitled", 31308, 31308),
                    _result(
                        "American Dad! (2005) - S05E16 - Delorean Story-An - [Amazon WEBDL]",
                        "verified",
                        1055,
                        1055,
                    ),
                ]
            },
        )
    )
    download_route = respx.post(f"{BASE_URL}/download").mock(
        return_value=httpx.Response(200, json={"link": "https://dl.opensubtitles.com/sub/1.srt"})
    )
    respx.get("https://dl.opensubtitles.com/sub/1.srt").mock(
        return_value=httpx.Response(200, text="content")
    )
    service = await make_service(cfg, imdb="tt397306")

    result = await service.get(5016, **_TITLE_KWARGS
    )

    assert result is not None
    assert json.loads(download_route.calls[0].request.content) == {"file_id": 1055}


@respx.mock
async def test_search_rejects_wrong_episode_and_untitled_results(tmp_path):
    """A bucket holding only provably-wrong and unverifiable uploads serves
    nothing: no download is attempted, nothing is cached, and the quota
    reservation is rolled back."""
    cfg = make_cfg(tmp_path)
    _mock_login()
    respx.get(f"{BASE_URL}/subtitles").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    _result("American Dad S05E16 Bully for Steve.DVDRip", "x", 1, 548),
                    _result("American Dad.S05E16.HDTV.XviD.LOL", "untitled", 2, 31308),
                ]
            },
        )
    )
    download_route = respx.post(f"{BASE_URL}/download").mock(
        return_value=httpx.Response(200, json={"link": "https://dl.opensubtitles.com/x.srt"})
    )
    service = await make_service(cfg, imdb="tt397306")

    result = await service.get(5016, **_TITLE_KWARGS
    )

    assert result is None
    assert len(download_route.calls) == 0
    assert not (Path(cfg.cache_dir) / "v2" / "123456").exists()
    assert service.quota_status() == {"used": 0, "limit": 20}


@respx.mock
async def test_search_verifies_against_file_name_for_pack_uploads(tmp_path):
    """Season-pack uploads carry the episode identity in files[].file_name,
    not in the release string (live example: American.Dad.S05.DVDRip-REWARD
    whose file_name names Bully For Steve)."""
    cfg = make_cfg(tmp_path)
    _mock_login()
    respx.get(f"{BASE_URL}/subtitles").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    _result(
                        "American.Dad.S05.DVDRip.XviD-REWARD",
                        "American.Dad.S05E16.Bully.For.Steve.DVDRip.XviD-REWARD.English",
                        1,
                        8683,
                    ),
                    _result(
                        "American.Dad.S05.DVDRip.XviD-REWARD",
                        "American.Dad.S05E16.Delorean.Story-An.DVDRip.XviD-REWARD.English",
                        2,
                        100,
                    ),
                ]
            },
        )
    )
    download_route = respx.post(f"{BASE_URL}/download").mock(
        return_value=httpx.Response(200, json={"link": "https://dl.opensubtitles.com/sub/2.srt"})
    )
    respx.get("https://dl.opensubtitles.com/sub/2.srt").mock(
        return_value=httpx.Response(200, text="content")
    )
    service = await make_service(cfg, imdb="tt397306")

    result = await service.get(5016, **_TITLE_KWARGS
    )

    assert result is not None
    assert json.loads(download_route.calls[0].request.content) == {"file_id": 2}


@respx.mock
async def test_no_episode_title_keeps_legacy_download_count_pick(tmp_path):
    """Without an expected title (episode_title=None) verification is
    impossible; selection falls back to best-by-download-count so
    title-less episodes keep getting served."""
    cfg = make_cfg(tmp_path)
    _mock_login()
    respx.get(f"{BASE_URL}/subtitles").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    _result("American Dad.S05E16.HDTV.XviD.LOL", "untitled", 7, 31308),
                    _result("American Dad S05E16 something", "x", 8, 100),
                ]
            },
        )
    )
    download_route = respx.post(f"{BASE_URL}/download").mock(
        return_value=httpx.Response(200, json={"link": "https://dl.opensubtitles.com/sub/7.srt"})
    )
    respx.get("https://dl.opensubtitles.com/sub/7.srt").mock(
        return_value=httpx.Response(200, text="content")
    )
    service = await make_service(cfg, imdb="tt397306")

    result = await service.get(5016)

    assert result is not None
    assert json.loads(download_route.calls[0].request.content) == {"file_id": 7}


@respx.mock
async def test_legacy_v1_cache_file_is_ignored(tmp_path):
    """Files cached before title verification (the v1 generation, directly
    under <cache>/<tvdb>/) are an unverified -- and in production, provably
    poisoned -- generation: their presence must not satisfy a lookup."""
    cfg = make_cfg(tmp_path)
    write_srt(Path(cfg.cache_dir) / "123456" / "S05E16.en.srt", "poisoned v1 content")
    _mock_login()
    respx.get(f"{BASE_URL}/subtitles").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    _result("American Dad! - S05E16 - Delorean Story-An", "ok", 9, 10),
                ]
            },
        )
    )
    download_route = respx.post(f"{BASE_URL}/download").mock(
        return_value=httpx.Response(200, json={"link": "https://dl.opensubtitles.com/sub/9.srt"})
    )
    respx.get("https://dl.opensubtitles.com/sub/9.srt").mock(
        return_value=httpx.Response(200, text="fresh verified content")
    )
    service = await make_service(cfg, imdb="tt397306")

    result = await service.get(5016, **_TITLE_KWARGS
    )

    assert result == Path(cfg.cache_dir) / "v2" / "123456" / "S05E16.en.srt"
    assert result.read_text() == "fresh verified content"
    assert len(download_route.calls) == 1


@respx.mock
async def test_episode_without_tvdb_numbers_refused_without_network(tmp_path):
    """Provider queries and cache keys are tvdb-numbered, so an episode
    maparr maps to no tvdb season/episode cannot be expressed as a query --
    the service refuses (None, no calls) rather than substituting the
    show's own lane numbers, which are a different system's."""
    cfg = make_cfg(tmp_path)
    unmapped = maparr_episode(5016, 5, 16)
    unmapped["alt"].pop("tvdb")
    service = await make_service(cfg, maparr=make_maparr(episodes=[unmapped]))

    result = await service.get(5016)

    assert result is None
    assert len(respx.calls) == 0


@respx.mock
async def test_unknown_episode_id_refused_without_network(tmp_path):
    cfg = make_cfg(tmp_path)
    service = await make_service(cfg)

    result = await service.get(999999)

    assert result is None
    assert len(respx.calls) == 0


@respx.mock
async def test_maparr_outage_is_a_miss_not_a_raise(tmp_path):
    """`get()` never raises to its callers (whisper-subs abstains on a
    None), and a maparr outage is no different from any other miss."""
    cfg = make_cfg(tmp_path)
    maparr = make_maparr()

    async def boom(episode_id):
        raise MaparrUnavailable("maparr unreachable")

    maparr.episode = boom
    service = await make_service(cfg, maparr=maparr)

    assert await service.get(1002) is None
    assert len(respx.calls) == 0


@respx.mock
async def test_a_bug_in_the_lookup_is_not_swallowed_as_a_miss(tmp_path):
    """Only `MaparrError` is treated as a miss. A programming error must
    surface as a plugin error rather than disappearing into an abstain that
    reads as "the provider had nothing"."""
    cfg = make_cfg(tmp_path)
    maparr = make_maparr()

    async def boom(episode_id):
        raise TypeError("someone changed the document shape")

    maparr.episode = boom
    service = await make_service(cfg, maparr=maparr)

    with pytest.raises(TypeError):
        await service.get(1002)
