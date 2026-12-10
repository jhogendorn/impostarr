from __future__ import annotations

import json

import httpx
import pytest
import respx

from impostarr.config import MaparrConfig
from impostarr.maparr import (
    MaparrClient,
    MaparrError,
    MaparrUnavailable,
    external_ids_snapshot,
    label_from_document,
    sonarr_episode_id,
)

BASE_URL = "http://maparr.test"


def make_cfg(**overrides) -> MaparrConfig:
    defaults = {"url": BASE_URL, "api_key": "test-key", "cache_ttl_s": 600, "timeout_s": 5.0}
    defaults.update(overrides)
    return MaparrConfig(**defaults)


class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# Every httpx.AsyncClient make_client() opens is tracked here and closed
# by the autouse _close_clients fixture below, so tests don't each need
# their own teardown.
_open_clients: list[httpx.AsyncClient] = []


def make_client(cfg: MaparrConfig | None = None, clock=None) -> MaparrClient:
    http = httpx.AsyncClient(follow_redirects=True)
    _open_clients.append(http)
    kwargs = {"clock": clock} if clock is not None else {}
    return MaparrClient(cfg or make_cfg(), http, **kwargs)


@pytest.fixture(autouse=True)
async def _close_clients():
    yield
    for http in _open_clients:
        await http.aclose()
    _open_clients.clear()


EPISODE_DOC = {
    "id": 26,
    "show": 3,
    "title": "Delorean Story-An",
    "numbering": "tvdb",
    "alt": {
        "tvdb": {"id": 560991, "season": 5, "episode": 16, "join": "id"},
        "tvmaze": {"id": 14200, "season": 4, "episode": 16, "join": "title"},
        "addic7ed": {"season": 4, "episode": 9, "join": "title"},
        "sonarr": {"main": {"id": 699, "join": "id"}},
    },
    "aka": [],
    "resources": {"subtitles": {}},
}


# -- health -------------------------------------------------------------


@respx.mock
async def test_health_success_returns_body_no_api_key_header():
    route = respx.get(f"{BASE_URL}/api/v1/health").mock(
        return_value=httpx.Response(200, json={"db": "ok", "instances": {}})
    )
    client = make_client()

    body = await client.health()

    assert body == {"db": "ok", "instances": {}}
    assert "x-api-key" not in route.calls.last.request.headers


@respx.mock
async def test_health_non_200_raises_unavailable():
    respx.get(f"{BASE_URL}/api/v1/health").mock(
        return_value=httpx.Response(503, json={"db": "error"})
    )
    client = make_client()

    with pytest.raises(MaparrUnavailable, match="503"):
        await client.health()


@respx.mock
async def test_health_transport_error_raises_unavailable():
    respx.get(f"{BASE_URL}/api/v1/health").mock(side_effect=httpx.ConnectError("refused"))
    client = make_client()

    with pytest.raises(MaparrUnavailable):
        await client.health()


@respx.mock
async def test_health_200_with_malformed_body_raises_unavailable():
    respx.get(f"{BASE_URL}/api/v1/health").mock(
        return_value=httpx.Response(200, text="not json")
    )
    client = make_client()

    with pytest.raises(MaparrUnavailable):
        await client.health()


@respx.mock
async def test_health_200_with_non_object_body_raises_unavailable():
    respx.get(f"{BASE_URL}/api/v1/health").mock(return_value=httpx.Response(200, json=[1, 2, 3]))
    client = make_client()

    with pytest.raises(MaparrUnavailable):
        await client.health()


# -- show / episode by id ------------------------------------------------


@respx.mock
async def test_show_success_sends_api_key():
    route = respx.get(f"{BASE_URL}/api/v1/show/3").mock(
        return_value=httpx.Response(200, json={"id": 3, "title": "American Dad", "alt": {}})
    )
    client = make_client()

    doc = await client.show(3)

    assert doc == {"id": 3, "title": "American Dad", "alt": {}}
    assert route.calls.last.request.headers["x-api-key"] == "test-key"


@respx.mock
async def test_show_404_returns_none_and_is_not_cached():
    route = respx.get(f"{BASE_URL}/api/v1/show/99").mock(return_value=httpx.Response(404))
    client = make_client()

    first = await client.show(99)
    second = await client.show(99)

    assert first is None
    assert second is None
    assert route.call_count == 2


@respx.mock
async def test_show_5xx_raises_unavailable():
    """A 5xx is maparr failing, not the request being wrong: callers retry
    it like a transport error."""
    respx.get(f"{BASE_URL}/api/v1/show/5").mock(return_value=httpx.Response(500, text="boom"))
    client = make_client()

    with pytest.raises(MaparrUnavailable):
        await client.show(5)


@respx.mock
async def test_show_4xx_raises_maparr_error_not_unavailable():
    respx.get(f"{BASE_URL}/api/v1/show/5").mock(return_value=httpx.Response(400, text="bad"))
    client = make_client()

    with pytest.raises(MaparrError) as excinfo:
        await client.show(5)
    assert not isinstance(excinfo.value, MaparrUnavailable)


@respx.mock
async def test_show_transport_error_raises_unavailable():
    respx.get(f"{BASE_URL}/api/v1/show/5").mock(side_effect=httpx.ConnectError("refused"))
    client = make_client()

    with pytest.raises(MaparrUnavailable):
        await client.show(5)


@respx.mock
async def test_show_200_with_unparseable_json_raises_maparr_error():
    respx.get(f"{BASE_URL}/api/v1/show/5").mock(
        return_value=httpx.Response(200, text="not json")
    )
    client = make_client()

    with pytest.raises(MaparrError):
        await client.show(5)


@respx.mock
async def test_find_shows_wrong_container_shape_raises_maparr_error():
    """`find_shows` expects a list body (`empty=[]`); a maparr response
    that's a bare object would otherwise reach `results[0]` in
    `show_by_sonarr` as a raw KeyError instead of a clean MaparrError."""
    query = {"alt": {"sonarr": {"main": {"id": 42}}}}
    respx.get(
        f"{BASE_URL}/api/v1/show/", params={"query": json.dumps(query, sort_keys=True)}
    ).mock(return_value=httpx.Response(200, json={"id": 3}))
    client = make_client()

    with pytest.raises(MaparrError):
        await client.find_shows(query)


@respx.mock
async def test_base_url_trailing_slash_is_stripped():
    route = respx.get(f"{BASE_URL}/api/v1/show/3").mock(
        return_value=httpx.Response(200, json={"id": 3, "title": "American Dad", "alt": {}})
    )
    client = make_client(make_cfg(url=f"{BASE_URL}/"))

    doc = await client.show(3)

    assert doc == {"id": 3, "title": "American Dad", "alt": {}}
    assert route.call_count == 1


@respx.mock
async def test_show_memoized_second_call_makes_no_request():
    route = respx.get(f"{BASE_URL}/api/v1/show/3").mock(
        return_value=httpx.Response(200, json={"id": 3, "title": "American Dad", "alt": {}})
    )
    client = make_client()

    first = await client.show(3)
    second = await client.show(3)

    assert first == second
    assert route.call_count == 1


@respx.mock
async def test_memo_ttl_expiry_refetches():
    route = respx.get(f"{BASE_URL}/api/v1/show/3").mock(
        return_value=httpx.Response(200, json={"id": 3, "title": "American Dad", "alt": {}})
    )
    clock = FakeClock()
    client = make_client(make_cfg(cache_ttl_s=60), clock=clock)

    await client.show(3)
    clock.advance(61)
    await client.show(3)

    assert route.call_count == 2


@respx.mock
async def test_memo_within_ttl_reuses_cached_value():
    route = respx.get(f"{BASE_URL}/api/v1/show/3").mock(
        return_value=httpx.Response(200, json={"id": 3, "title": "American Dad", "alt": {}})
    )
    clock = FakeClock()
    client = make_client(make_cfg(cache_ttl_s=60), clock=clock)

    await client.show(3)
    clock.advance(59)
    await client.show(3)

    assert route.call_count == 1


@respx.mock
async def test_show_follows_301_to_survivor():
    respx.get(f"{BASE_URL}/api/v1/show/7").mock(
        return_value=httpx.Response(301, headers={"Location": f"{BASE_URL}/api/v1/show/3"})
    )
    respx.get(f"{BASE_URL}/api/v1/show/3").mock(
        return_value=httpx.Response(200, json={"id": 3, "title": "American Dad", "alt": {}})
    )
    client = make_client()

    doc = await client.show(7)

    assert doc == {"id": 3, "title": "American Dad", "alt": {}}


@respx.mock
async def test_episode_success():
    respx.get(f"{BASE_URL}/api/v1/episode/26").mock(
        return_value=httpx.Response(200, json=EPISODE_DOC)
    )
    client = make_client()

    doc = await client.episode(26)

    assert doc == EPISODE_DOC


@respx.mock
async def test_episode_404_returns_none():
    respx.get(f"{BASE_URL}/api/v1/episode/999").mock(return_value=httpx.Response(404))
    client = make_client()

    assert await client.episode(999) is None


@respx.mock
async def test_episode_follows_301_to_survivor():
    respx.get(f"{BASE_URL}/api/v1/episode/12").mock(
        return_value=httpx.Response(301, headers={"Location": f"{BASE_URL}/api/v1/episode/26"})
    )
    respx.get(f"{BASE_URL}/api/v1/episode/26").mock(
        return_value=httpx.Response(200, json=EPISODE_DOC)
    )
    client = make_client()

    assert await client.episode(12) == EPISODE_DOC


# -- episodes_for_show ----------------------------------------------------


@respx.mock
async def test_episodes_for_show_specials_param():
    route = respx.get(f"{BASE_URL}/api/v1/show/3/episode/", params={"specials": "true"}).mock(
        return_value=httpx.Response(200, json=[EPISODE_DOC])
    )
    client = make_client()

    result = await client.episodes_for_show(3, specials=True)

    assert result == [EPISODE_DOC]
    assert route.call_count == 1


@respx.mock
async def test_episodes_for_show_specials_false_is_separate_memo_key():
    respx.get(f"{BASE_URL}/api/v1/show/3/episode/", params={"specials": "true"}).mock(
        return_value=httpx.Response(200, json=[EPISODE_DOC])
    )
    route_false = respx.get(
        f"{BASE_URL}/api/v1/show/3/episode/", params={"specials": "false"}
    ).mock(return_value=httpx.Response(200, json=[]))
    client = make_client()

    await client.episodes_for_show(3, specials=True)
    result_false = await client.episodes_for_show(3, specials=False)

    assert result_false == []
    assert route_false.call_count == 1


# -- find_shows / find_episodes -------------------------------------------


@respx.mock
async def test_find_shows_url_encodes_query_json():
    query = {"alt": {"sonarr": {"main": {"id": 42}}}}
    route = respx.get(
        f"{BASE_URL}/api/v1/show/", params={"query": json.dumps(query, sort_keys=True)}
    ).mock(return_value=httpx.Response(200, json=[{"id": 3, "title": "American Dad", "alt": {}}]))
    client = make_client()

    result = await client.find_shows(query)

    assert result == [{"id": 3, "title": "American Dad", "alt": {}}]
    assert route.call_count == 1


@respx.mock
async def test_find_shows_memoized_by_query():
    query = {"alt": {"sonarr": {"main": {"id": 42}}}}
    route = respx.get(
        f"{BASE_URL}/api/v1/show/", params={"query": json.dumps(query, sort_keys=True)}
    ).mock(return_value=httpx.Response(200, json=[{"id": 3}]))
    client = make_client()

    await client.find_shows(query)
    await client.find_shows(query)

    assert route.call_count == 1


@respx.mock
async def test_find_episodes_global():
    query = {"alt": {"sonarr": {"main": {"id": 699}}}}
    route = respx.get(
        f"{BASE_URL}/api/v1/episode/", params={"query": json.dumps(query, sort_keys=True)}
    ).mock(return_value=httpx.Response(200, json=[EPISODE_DOC]))
    client = make_client()

    result = await client.find_episodes(query)

    assert result == [EPISODE_DOC]
    assert route.call_count == 1


@respx.mock
async def test_find_episodes_scoped_to_show():
    query = {"title": "Delorean Story-An"}
    route = respx.get(
        f"{BASE_URL}/api/v1/show/3/episode/", params={"query": json.dumps(query, sort_keys=True)}
    ).mock(return_value=httpx.Response(200, json=[EPISODE_DOC]))
    client = make_client()

    result = await client.find_episodes(query, show_id=3)

    assert result == [EPISODE_DOC]
    assert route.call_count == 1


@respx.mock
async def test_find_episodes_memoized_regardless_of_query_key_order():
    """`sort_keys=True` on the JSON-serialised memo key means two calls
    with the same query dict written in different key insertion order
    share one memo entry -- a plain (unsorted) `json.dumps` would produce
    two different memo keys for the same logical query, and this asserts
    only one request is actually made."""
    ordered = {"title": "Delorean Story-An", "alt": {"sonarr": {"main": {"id": 699}}}}
    reordered = {"alt": {"sonarr": {"main": {"id": 699}}}, "title": "Delorean Story-An"}
    assert list(ordered.keys()) != list(reordered.keys())
    route = respx.get(
        f"{BASE_URL}/api/v1/episode/", params={"query": json.dumps(ordered, sort_keys=True)}
    ).mock(return_value=httpx.Response(200, json=[EPISODE_DOC]))
    client = make_client()

    await client.find_episodes(ordered)
    await client.find_episodes(reordered)

    assert route.call_count == 1


@respx.mock
async def test_find_episodes_404_returns_empty_list_and_is_not_cached():
    query = {"alt": {"sonarr": {"main": {"id": 699}}}}
    route = respx.get(
        f"{BASE_URL}/api/v1/episode/", params={"query": json.dumps(query, sort_keys=True)}
    ).mock(return_value=httpx.Response(404))
    client = make_client()

    first = await client.find_episodes(query)
    second = await client.find_episodes(query)

    assert first == []
    assert second == []
    assert route.call_count == 2


@respx.mock
async def test_find_shows_404_returns_empty_list_and_is_not_cached():
    query = {"alt": {"sonarr": {"main": {"id": 42}}}}
    route = respx.get(
        f"{BASE_URL}/api/v1/show/", params={"query": json.dumps(query, sort_keys=True)}
    ).mock(return_value=httpx.Response(404))
    client = make_client()

    first = await client.find_shows(query)
    second = await client.find_shows(query)

    assert first == []
    assert second == []
    assert route.call_count == 2


@pytest.mark.parametrize("method", ["find_shows", "find_episodes"])
@respx.mock
async def test_empty_search_result_is_not_cached(method):
    """maparr answers a search with no match as `200 []`, not 404 (its
    `list_shows`/`list_episodes` routes), so the 404 escape alone would
    memoise "not found" for the whole TTL."""
    query = {"alt": {"sonarr": {"main": {"id": 42}}}}
    path = "show" if method == "find_shows" else "episode"
    route = respx.get(
        f"{BASE_URL}/api/v1/{path}/", params={"query": json.dumps(query, sort_keys=True)}
    ).mock(return_value=httpx.Response(200, json=[]))
    client = make_client()

    first = await getattr(client, method)(query)
    second = await getattr(client, method)(query)

    assert first == []
    assert second == []
    assert route.call_count == 2


# -- sonarr helpers ---------------------------------------------------------


@respx.mock
async def test_show_by_sonarr_returns_first_result():
    query = {"alt": {"sonarr": {"main": {"id": 42}}}}
    respx.get(
        f"{BASE_URL}/api/v1/show/", params={"query": json.dumps(query, sort_keys=True)}
    ).mock(return_value=httpx.Response(200, json=[{"id": 3, "title": "American Dad"}]))
    client = make_client()

    result = await client.show_by_sonarr("main", 42)

    assert result == {"id": 3, "title": "American Dad"}


@respx.mock
async def test_show_by_sonarr_empty_result_returns_none():
    query = {"alt": {"sonarr": {"main": {"id": 42}}}}
    respx.get(
        f"{BASE_URL}/api/v1/show/", params={"query": json.dumps(query, sort_keys=True)}
    ).mock(return_value=httpx.Response(200, json=[]))
    client = make_client()

    assert await client.show_by_sonarr("main", 42) is None


@respx.mock
async def test_episode_by_sonarr_returns_first_result():
    query = {"alt": {"sonarr": {"main": {"id": 699}}}}
    respx.get(
        f"{BASE_URL}/api/v1/episode/", params={"query": json.dumps(query, sort_keys=True)}
    ).mock(return_value=httpx.Response(200, json=[EPISODE_DOC]))
    client = make_client()

    assert await client.episode_by_sonarr("main", 699) == EPISODE_DOC


@respx.mock
async def test_episodes_by_sonarr_maps_each_id_and_reuses_memo():
    query_699 = {"alt": {"sonarr": {"main": {"id": 699}}}}
    query_700 = {"alt": {"sonarr": {"main": {"id": 700}}}}
    route_699 = respx.get(
        f"{BASE_URL}/api/v1/episode/", params={"query": json.dumps(query_699, sort_keys=True)}
    ).mock(return_value=httpx.Response(200, json=[EPISODE_DOC]))
    route_700 = respx.get(
        f"{BASE_URL}/api/v1/episode/", params={"query": json.dumps(query_700, sort_keys=True)}
    ).mock(return_value=httpx.Response(200, json=[]))
    client = make_client()

    result = await client.episodes_by_sonarr("main", [699, 700, 699])

    assert result == {699: EPISODE_DOC, 700: None}
    assert route_699.call_count == 1
    assert route_700.call_count == 1


# -- invalidate --------------------------------------------------------


@respx.mock
async def test_invalidate_drops_the_memo():
    route = respx.get(f"{BASE_URL}/api/v1/show/3").mock(
        return_value=httpx.Response(200, json={"id": 3, "title": "American Dad", "alt": {}})
    )
    client = make_client()

    await client.show(3)
    client.invalidate()
    await client.show(3)

    assert route.call_count == 2


# -- module-level helpers ---------------------------------------------------


def test_label_from_document_reads_tvdb_alt_and_title():
    label = label_from_document(EPISODE_DOC)

    assert label.id == 26
    assert label.season == 5
    assert label.episode == 16
    assert label.title == "Delorean Story-An"
    assert label.tvdb_id == 560991
    assert label.as_dict() == {
        "id": 26,
        "season": 5,
        "episode": 16,
        "title": "Delorean Story-An",
        "tvdb_id": 560991,
    }


def test_label_from_document_missing_tvdb_alt_yields_none_fields():
    doc = {"id": 1, "title": "Untitled", "alt": {}}

    label = label_from_document(doc)

    assert label.id == 1
    assert label.season is None
    assert label.episode is None
    assert label.tvdb_id is None
    assert label.title == "Untitled"


def test_sonarr_episode_id_present():
    assert sonarr_episode_id(EPISODE_DOC, "main") == 699


def test_sonarr_episode_id_missing_instance_returns_none():
    assert sonarr_episode_id(EPISODE_DOC, "other") is None


def test_sonarr_episode_id_missing_sonarr_key_returns_none():
    assert sonarr_episode_id({"id": 1, "alt": {}}, "main") is None


def test_external_ids_snapshot_excludes_sonarr_and_entries_without_id():
    snapshot = external_ids_snapshot(EPISODE_DOC)

    assert snapshot == {"tvdb": 560991, "tvmaze": 14200}
