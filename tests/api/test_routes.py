from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from datetime import UTC, datetime, timedelta
from typing import ClassVar
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select

from impostarr import jobs
from impostarr.candidates import InSeriesCandidate
from impostarr.config import (
    MaparrConfig,
    RefSubsConfig,
    Settings,
    SonarrInstance,
    ThrottleConfig,
    TrashConfig,
    WorkersConfig,
)
from impostarr.dag.report import CandidateScore, NodeReport
from impostarr.discovery import Discoverer, DiscoveryResult
from impostarr.jobs import claim_next
from impostarr.main import create_app
from impostarr.maparr import MaparrUnavailable
from impostarr.models import (
    Asset,
    File,
    FrameHash,
    Instance,
    Job,
    PhashCorpusEntry,
    TrashItem,
    Verdict,
)
from impostarr.models import PluginResult as PluginResultRow
from impostarr.refsubs import RefSubService
from impostarr.worker import WorkerPool
from tests.plugins.conftest import StubMaparr, maparr_episode, maparr_show

API_PREFIX = "/api/v1"
BASE_URL = "http://sonarr.test:8989"
API_KEY = "test-api-key"
MAPARR_URL = "http://maparr.test"
# maparr's ids are deliberately not Sonarr's anywhere in this file: a maparr
# episode id is its Sonarr id + 9000, and the show is maparr 7 for Sonarr
# series 42. A response that renders 9101 has therefore proven the
# translation rather than passing on an id that happened to be shared.
MAPARR_SHOW_ID = 7
MAPARR_ID_OFFSET = 9000


# -- fixtures / helpers -----------------------------------------------------


@pytest.fixture(autouse=True)
def _stub_maparr_health(monkeypatch):
    """Stubs the startup health gate (main.create_app's lifespan) so a
    `with TestClient(app):` in this file doesn't need a real maparr
    instance reachable -- see MaparrClient's contract in maparr.py.
    Autouse: every test in this file that builds a `create_app` and enters
    its lifespan gets this for free; a test that needs different health
    behaviour (the lifespan tests below) overrides it explicitly with its
    own `monkeypatch.setattr` after this fixture has already run."""
    monkeypatch.setattr(
        "impostarr.maparr.MaparrClient.health",
        AsyncMock(return_value={"db": "ok", "instances": {}}),
    )


def _settings(tmp_path, **overrides) -> Settings:
    defaults = {"state_dir": tmp_path / "state", "maparr": MaparrConfig(url=MAPARR_URL)}
    defaults.update(overrides)
    return Settings(**defaults)


def maparr_series(series_id: int = 42, **overrides) -> dict:
    """The show document maparr holds for Sonarr series `series_id`."""
    show = maparr_show(id=MAPARR_SHOW_ID, title="Test Show", **overrides)
    show["alt"]["sonarr"] = {"main": {"id": series_id, "join": "spine"}}
    return show


def maparr_ep(sonarr_id: int, season: int, episode: int, title: str) -> dict:
    """The episode document maparr holds for Sonarr episode `sonarr_id`.
    Its own id is `sonarr_id + MAPARR_ID_OFFSET`, its `alt.tvdb.id` is
    `500000 + that`."""
    doc = maparr_episode(
        MAPARR_ID_OFFSET + sonarr_id, season, episode, sonarr_id=sonarr_id, show=MAPARR_SHOW_ID
    )
    doc["title"] = title
    return doc


# The show every test here shares, in maparr's own (aired) order. Sonarr
# episode 101 is the one `_make_file` claims by default.
DEFAULT_MAPARR_EPISODES = [
    maparr_ep(101, 1, 1, "Pilot"),
    maparr_ep(102, 1, 2, "Second"),
    maparr_ep(103, 1, 3, "Third"),
    maparr_ep(201, 2, 1, "S2E1"),
]


def stub_maparr(series_id: int = 42, episodes: list[dict] | None = None) -> StubMaparr:
    return StubMaparr(
        maparr_series(series_id),
        DEFAULT_MAPARR_EPISODES if episodes is None else episodes,
    )


def _counting(fn, calls: list, tag: str):
    """Wrap one `StubMaparr` read so every call appends `(tag,)` to
    `calls` — how a test counts round trips a memo is meant to collapse."""

    async def wrapper(*args, **kwargs):
        calls.append((tag,))
        return await fn(*args, **kwargs)

    return wrapper


class UnreachableMaparr:
    """Stands in for a maparr that is down: every read raises, the way
    `MaparrClient` does on a transport failure."""

    async def show_by_sonarr(self, *args, **kwargs):
        raise MaparrUnavailable("maparr request failed")

    async def episodes_for_show(self, *args, **kwargs):
        raise MaparrUnavailable("maparr request failed")

    async def episodes_by_sonarr(self, *args, **kwargs):
        raise MaparrUnavailable("maparr request failed")


@pytest.fixture
def app_no_instance(tmp_path):
    application = create_app(_settings(tmp_path))
    application.state.maparr = stub_maparr()
    return application


@pytest.fixture
def app(tmp_path, monkeypatch):
    # No real network from the discovery loop: poll_once is patched to a
    # no-op before create_app builds the Discoverer, and pool_size=0 keeps
    # the worker pool from racing our manually-created jobs.
    monkeypatch.setattr(Discoverer, "poll_once", AsyncMock(return_value=0))
    settings = _settings(
        tmp_path,
        sonarr=[
            SonarrInstance(
                name="main",
                url=BASE_URL,
                api_key=API_KEY,
                staging_dir=str(tmp_path / "staging"),
            )
        ],
        workers=WorkersConfig(pool_size=0),
        # Settings.trash defaults to /trash (real, unwritable in tests) —
        # anything that reaches Remediator.replace needs a trash dir it can
        # actually write to.
        trash=TrashConfig(dir=tmp_path / "trash"),
    )
    application = create_app(settings)
    # Routes read every label and every episode id through maparr; the
    # startup health gate is stubbed separately (`_stub_maparr_health`),
    # which leaves the real client in place for the lifespan's own check.
    application.state.maparr = stub_maparr()
    return application


def _session_factory(app):
    return app.state.session_factory


def _make_instance(session_factory, *, name="main") -> int:
    with session_factory() as session:
        instance = Instance(name=name, url=BASE_URL)
        session.add(instance)
        session.commit()
        return instance.id


def _make_file(session_factory, instance_id: int, **overrides) -> int:
    defaults = {
        "instance_id": instance_id,
        "sonarr_path": "/tv/Show/S01E01.mkv",
        "local_path": "/media/tv/Show/S01E01.mkv",
        "size": 1,
        "content_hash": "hash1",
        "series_id": 42,
        "episode_ids": [101],
        "episode_file_id": 9001,
        "quality": {},
        "languages": [],
    }
    defaults.update(overrides)
    with session_factory() as session:
        file = File(**defaults)
        session.add(file)
        session.commit()
        return file.id


def _make_job(session_factory, file_id: int, status: str = "pending", **overrides) -> int:
    with session_factory() as session:
        job = Job(file_id=file_id, status=status, **overrides)
        session.add(job)
        session.commit()
        return job.id


def _make_verdict(session_factory, job_id: int, **overrides) -> int:
    defaults = {"outcome": "quarantine", "source": "auto"}
    defaults.update(overrides)
    with session_factory() as session:
        verdict = Verdict(job_id=job_id, **defaults)
        session.add(verdict)
        session.commit()
        return verdict.id


def _get_job(session_factory, job_id: int) -> Job:
    with session_factory() as session:
        return session.get(Job, job_id)


def _make_trash_item(session_factory, tmp_path, **overrides) -> int:
    trash_path = overrides.pop("trash_path", None)
    original_path = overrides.pop("original_path", None)
    if trash_path is None:
        trash_path = tmp_path / "trash" / "main" / "S01E01.mkv-1"
        trash_path.parent.mkdir(parents=True, exist_ok=True)
        trash_path.write_bytes(b"trashed content")
    if original_path is None:
        original_path = tmp_path / "media" / "Show" / "S01E01.mkv"
    defaults = {
        "instance": "main",
        "original_path": str(original_path),
        "trash_path": str(trash_path),
        "size": 16,
        "series_id": 42,
        "episode_ids": [101],
        "expires_at": datetime.now(UTC) + timedelta(days=14),
    }
    defaults.update(overrides)
    with session_factory() as session:
        item = TrashItem(**defaults)
        session.add(item)
        session.commit()
        return item.id


def _get_trash_item(session_factory, item_id: int) -> TrashItem:
    with session_factory() as session:
        return session.get(TrashItem, item_id)


def mock_sonarr_series():
    """The one Sonarr lookup a route still makes: `external_ids.sonarr_url`
    needs Sonarr's own title slug, which maparr has no field for. So every
    `@respx.mock`-ed job-detail test needs this and nothing else — a
    second unmocked Sonarr route failing a test is the guard that no other
    label crept back onto Sonarr."""
    respx.get(f"{BASE_URL}/api/v3/series/42").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 42,
                "title": "Sonarr's Title",
                "tvdbId": 1,
                "imdbId": None,
                "tmdbId": None,
                "titleSlug": "test-show",
            },
        )
    )


# -- healthz / status -----------------------------------------------------


def test_healthz(app_no_instance):
    with TestClient(app_no_instance) as client:
        response = client.get(f"{API_PREFIX}/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_status_shape(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    _make_job(session_factory, file_id, status="quarantine")

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/status")

    assert response.status_code == 200
    body = response.json()
    assert body["instances"] == [
        {
            "name": "main",
            "url": BASE_URL,
            "history_watermark": None,
            "backfill_cursor": None,
            "last_polled_at": None,
            "last_backfilled_at": None,
        }
    ]
    assert body["queues"]["quarantine"] == 1
    assert set(body["queues"]) == {
        "hold", "pending", "active", "matched", "quarantine", "inconclusive", "error", "remediated",
    }
    assert body["workers"] == {"pool_size": 0}


def test_status_summary_splits_unprocessed_and_processed(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    for status in ("hold", "pending", "active", "matched", "quarantine", "inconclusive", "error", "remediated"):
        file_id = _make_file(session_factory, instance_id, episode_file_id=hash(status) % 100000)
        _make_job(session_factory, file_id, status=status)

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/status")

    body = response.json()
    assert body["summary"] == {"unprocessed": 3, "processed": 5}


def test_status_system_fields_present(app):
    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/status")

    body = response.json()
    assert set(body["system"]) == {"cpu_percent", "mem_percent"}
    assert isinstance(body["system"]["cpu_percent"], (int, float))
    assert isinstance(body["system"]["mem_percent"], (int, float))


def test_status_maparr_reflects_successful_health_check(app):
    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/status")

    body = response.json()["maparr"]
    assert body["reachable"] is True
    assert body["error"] is None
    assert body["checked_at"] is not None


def test_status_maparr_defaults_when_lifespan_never_ran(app):
    # No `with TestClient(app):` -- the lifespan (and therefore the health
    # check) never runs, exercising get_status's getattr default.
    client = TestClient(app)
    response = client.get(f"{API_PREFIX}/status")

    assert response.json()["maparr"] == {
        "reachable": False,
        "checked_at": None,
        "error": "not checked",
    }


def test_lifespan_skips_worker_pool_start_when_maparr_unhealthy(tmp_path, monkeypatch):
    monkeypatch.setattr(Discoverer, "poll_once", AsyncMock(return_value=0))
    start_mock = AsyncMock()
    monkeypatch.setattr(WorkerPool, "start", start_mock)
    # Opts out of the autouse success stub above -- this test needs the
    # health check to fail.
    monkeypatch.setattr(
        "impostarr.maparr.MaparrClient.health",
        AsyncMock(side_effect=MaparrUnavailable("503 service unavailable")),
    )
    settings = _settings(
        tmp_path,
        sonarr=[
            SonarrInstance(
                name="main", url=BASE_URL, api_key=API_KEY, staging_dir=str(tmp_path / "staging")
            )
        ],
        workers=WorkersConfig(pool_size=1),
        trash=TrashConfig(dir=tmp_path / "trash"),
    )
    app = create_app(settings)

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/status")

    start_mock.assert_not_called()
    body = response.json()["maparr"]
    assert body["reachable"] is False
    assert "503" in body["error"]


def test_lifespan_retries_maparr_health_and_starts_pool_once_healthy(tmp_path, monkeypatch):
    """maparr's health is 503 for minutes after its own restart: the gate
    must keep polling and start the pool on the first healthy answer, with
    /status.maparr following each poll, rather than staying shut for the
    life of the process."""
    monkeypatch.setattr(Discoverer, "poll_once", AsyncMock(return_value=0))
    monkeypatch.setattr("impostarr.main.MAPARR_RETRY_MIN_S", 0.01)
    started = threading.Event()
    monkeypatch.setattr(WorkerPool, "start", AsyncMock(side_effect=lambda: started.set()))
    health = AsyncMock(
        side_effect=[
            MaparrUnavailable("503 starting"),
            MaparrUnavailable("503 starting"),
            {"db": "ok"},
        ]
    )
    monkeypatch.setattr("impostarr.maparr.MaparrClient.health", health)
    settings = _settings(
        tmp_path,
        sonarr=[
            SonarrInstance(
                name="main", url=BASE_URL, api_key=API_KEY, staging_dir=str(tmp_path / "staging")
            )
        ],
        workers=WorkersConfig(pool_size=1),
        trash=TrashConfig(dir=tmp_path / "trash"),
    )
    app = create_app(settings)

    with TestClient(app) as client:
        assert client.get(f"{API_PREFIX}/status").json()["maparr"]["reachable"] is False
        assert started.wait(timeout=5)
        body = client.get(f"{API_PREFIX}/status").json()["maparr"]

    assert health.await_count == 3
    assert body["reachable"] is True
    assert body["error"] is None


def test_lifespan_starts_worker_pool_when_maparr_healthy(tmp_path, monkeypatch):
    monkeypatch.setattr(Discoverer, "poll_once", AsyncMock(return_value=0))
    start_mock = AsyncMock()
    monkeypatch.setattr(WorkerPool, "start", start_mock)
    settings = _settings(
        tmp_path,
        sonarr=[
            SonarrInstance(
                name="main", url=BASE_URL, api_key=API_KEY, staging_dir=str(tmp_path / "staging")
            )
        ],
        workers=WorkersConfig(pool_size=1),
        trash=TrashConfig(dir=tmp_path / "trash"),
    )
    app = create_app(settings)

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/status")

    start_mock.assert_called_once()
    assert response.json()["maparr"]["reachable"] is True


def test_status_approval_required_defaults_false(app):
    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/status")
    assert response.json()["approval_required"] is False


def test_status_approval_required_reflects_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(Discoverer, "poll_once", AsyncMock(return_value=0))
    settings = _settings(tmp_path, approval_required=True)
    app = create_app(settings)
    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/status")
    assert response.json()["approval_required"] is True


def test_status_active_jobs_shape(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="pending")
    with session_factory() as session:
        claim_next(session, "worker-1")

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/status")

    body = response.json()
    assert len(body["active_jobs"]) == 1
    entry = body["active_jobs"][0]
    assert entry["job_id"] == job_id
    assert entry["instance"] == "main"
    assert entry["series_id"] == 42
    assert entry["sonarr_path"] == "/tv/Show/S01E01.mkv"
    assert entry["claimed_by"] == "worker-1"
    assert entry["claimed_at"] is not None
    assert entry["elapsed_s"] >= 0


def test_create_app_with_empty_sonarr_boots_without_workers(app_no_instance):
    assert app_no_instance.state.pool_size == 0
    with TestClient(app_no_instance) as client:
        response = client.get(f"{API_PREFIX}/healthz")
    assert response.status_code == 200


def test_status_dry_run_defaults_false(app):
    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/status")
    assert response.json()["dry_run"] is False


def test_status_dry_run_reflects_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(Discoverer, "poll_once", AsyncMock(return_value=0))
    settings = _settings(tmp_path, dry_run=True)
    app = create_app(settings)
    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/status")
    assert response.json()["dry_run"] is True


def test_status_paused_defaults_false(app):
    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/status")
    assert response.json()["paused"] is False


def test_status_paused_reflects_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(Discoverer, "poll_once", AsyncMock(return_value=0))
    settings = _settings(tmp_path, throttle=ThrottleConfig(paused=True))
    app = create_app(settings)
    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/status")
    assert response.json()["paused"] is True


def test_pause_endpoint_flips_runtime_flag_not_config(app):
    assert app.state.settings.throttle.paused is False
    with TestClient(app) as client:
        response = client.post(f"{API_PREFIX}/pause")
        assert response.status_code == 200
        assert response.json() == {"paused": True}

        status = client.get(f"{API_PREFIX}/status")
        assert status.json()["paused"] is True

    assert app.state.settings.throttle.paused is True


def test_resume_endpoint_clears_pause(tmp_path):
    settings = _settings(tmp_path, throttle=ThrottleConfig(paused=True))
    with TestClient(create_app(settings)) as client:
        response = client.post(f"{API_PREFIX}/resume")
        assert response.status_code == 200
        assert response.json() == {"paused": False}

        status = client.get(f"{API_PREFIX}/status")
        assert status.json()["paused"] is False


def test_status_refsubs_quota_defaults_present(app):
    # main.create_app defaults refsubs.cache_dir to <state_dir>/refsubs_cache
    # when unset, so quota tracking (and therefore `refsubs_quota`) is
    # always available out of the box, not just when explicitly configured.
    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/status")
    assert response.json()["refsubs_quota"] == {"used": 0, "limit": 20}


def test_status_refsubs_quota_reflects_usage(tmp_path, monkeypatch):
    monkeypatch.setattr(Discoverer, "poll_once", AsyncMock(return_value=0))
    cache_dir = tmp_path / "refsubs_cache"
    cache_dir.mkdir(parents=True)
    (cache_dir / "quota.json").write_text(
        json.dumps({"date": datetime.now(UTC).date().isoformat(), "count": 4})
    )
    settings = _settings(
        tmp_path, refsubs=RefSubsConfig(cache_dir=str(cache_dir), daily_quota=20)
    )
    app = create_app(settings)
    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/status")
    assert response.json()["refsubs_quota"] == {"used": 4, "limit": 20}


def test_status_trash_count_reflects_active_items_only(app, tmp_path):
    session_factory = _session_factory(app)
    _make_trash_item(session_factory, tmp_path)
    deleted_id = _make_trash_item(session_factory, tmp_path, trash_path=tmp_path / "trash/main/x-2")
    with session_factory() as session:
        item = session.get(TrashItem, deleted_id)
        item.deleted_at = datetime.now(UTC)
        item.outcome = "deleted"
        session.commit()

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/status")

    assert response.json()["trash_count"] == 1


# -- logs -------------------------------------------------------------------


def test_logs_endpoint_returns_captured_records(app):
    with TestClient(app) as client:
        logging.getLogger("impostarr.somewhere").warning("DRY-RUN: would do a thing")
        response = client.get(f"{API_PREFIX}/logs")

    assert response.status_code == 200
    body = response.json()
    messages = [item["message"] for item in body["items"]]
    assert "DRY-RUN: would do a thing" in messages


def test_logs_endpoint_filters_by_level(app):
    with TestClient(app) as client:
        logger = logging.getLogger("impostarr.somewhere")
        logger.info("info line")
        logger.error("error line")
        response = client.get(f"{API_PREFIX}/logs", params={"level": "ERROR"})

    assert response.status_code == 200
    messages = [item["message"] for item in response.json()["items"]]
    assert "error line" in messages
    assert "info line" not in messages


def test_logs_endpoint_respects_limit(app):
    with TestClient(app) as client:
        logger = logging.getLogger("impostarr.somewhere")
        for i in range(5):
            logger.info("msg-%d", i)
        response = client.get(f"{API_PREFIX}/logs", params={"limit": 2})

    items = response.json()["items"]
    assert len(items) == 2
    assert items[-1]["message"] == "msg-4"


def test_create_app_wires_shared_refsubservice_into_every_instance_deps(tmp_path, monkeypatch):
    # Regression: create_app used to pass refsubs=None into every
    # PipelineDeps, so whisper-subs' ctx.refsubs.get(...) call always
    # failed (caught internally -> status "error"), permanently dead.
    # No respx mocking needed: RefSubService/httpx.AsyncClient construction
    # makes no network calls.
    monkeypatch.setattr(Discoverer, "poll_once", AsyncMock(return_value=0))
    settings = _settings(
        tmp_path,
        sonarr=[
            SonarrInstance(
                name="one", url=BASE_URL, api_key=API_KEY, staging_dir=str(tmp_path / "staging1")
            ),
            SonarrInstance(
                name="two", url=BASE_URL, api_key=API_KEY, staging_dir=str(tmp_path / "staging2")
            ),
        ],
        workers=WorkersConfig(pool_size=0),
    )
    app = create_app(settings)

    deps_per_instance = app.state.deps_per_instance
    assert set(deps_per_instance) == {"one", "two"}
    refsubs_one = deps_per_instance["one"].refsubs
    refsubs_two = deps_per_instance["two"].refsubs
    assert refsubs_one is not None
    assert isinstance(refsubs_one, RefSubService)
    assert refsubs_one is refsubs_two  # instance-agnostic service, shared


def test_static_mount_absent_api_still_up(tmp_path, monkeypatch):
    # _resolve_web_dist anchors to the repo root (see main.py), so this
    # can't be forced to "absent" via chdir isolation alone — a local
    # `npm run build` leaving web/dist on disk would make that flaky.
    # Monkeypatch the resolver directly, before create_app() runs (the
    # app_no_instance fixture builds too early for that), to a path that
    # genuinely doesn't exist.
    monkeypatch.setattr("impostarr.main._resolve_web_dist", lambda: tmp_path / "nonexistent-dist")
    app = create_app(_settings(tmp_path))

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/healthz")
        root_response = client.get("/")
    assert response.status_code == 200
    assert root_response.status_code == 404


def test_static_mount_present_serves_index(tmp_path, monkeypatch):
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    (dist_dir / "index.html").write_text("<html><body>hello from web/dist</body></html>")
    monkeypatch.setattr("impostarr.main._resolve_web_dist", lambda: dist_dir)
    app = create_app(_settings(tmp_path))

    with TestClient(app) as client:
        response = client.get("/")

    assert response.status_code == 200
    assert "hello from web/dist" in response.text


def test_static_mount_cache_headers(tmp_path, monkeypatch):
    dist_dir = tmp_path / "dist"
    (dist_dir / "assets").mkdir(parents=True)
    (dist_dir / "index.html").write_text("<html><body>spa</body></html>")
    (dist_dir / "assets" / "index-abc123.js").write_text("console.log('x')")
    monkeypatch.setattr("impostarr.main._resolve_web_dist", lambda: dist_dir)
    app = create_app(_settings(tmp_path))

    with TestClient(app) as client:
        index_response = client.get("/")
        asset_response = client.get("/assets/index-abc123.js")

    assert index_response.headers["cache-control"] == "no-cache"
    assert asset_response.headers["cache-control"] == "public, max-age=31536000, immutable"


# -- queues -----------------------------------------------------------------


@respx.mock
def test_queues_paging_and_ordering(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    ids = []
    for i in range(3):
        file_id = _make_file(session_factory, instance_id, episode_file_id=9000 + i)
        job_id = _make_job(session_factory, file_id, status="quarantine")
        with session_factory() as session:
            job = session.get(Job, job_id)
            job.updated_at = datetime(2026, 1, 1, tzinfo=UTC).replace(hour=i)
            session.commit()
        ids.append(job_id)

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/queues/quarantine", params={"page_size": 2})

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 3
    assert len(body["items"]) == 2
    # Ordered updated_at desc: last-created job (hour=2) first.
    assert body["items"][0]["job_id"] == ids[2]
    assert body["items"][1]["job_id"] == ids[1]
    assert body["items"][0]["file"]["series_id"] == 42


# -- queue rows resolve series title / episode label (item 17: raw ids) -----


def test_queues_resolves_series_title_and_episode_label(app):
    app.state.maparr = stub_maparr(episodes=[maparr_ep(101, 1, 1, "Pilot")])
    app.state.maparr.show_doc["title"] = "American Dad!"
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)  # Sonarr episode 101
    _make_job(session_factory, file_id, status="quarantine")

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/queues/quarantine")

    file = response.json()["items"][0]["file"]
    assert file["series_title"] == "American Dad!"
    assert file["episode_label"] == "S01E01"
    # The tvdb id is maparr's `alt.tvdb.id` for episode 9101, not Sonarr's.
    assert file["episode_tvdb_ids"] == [509101]
    # ...while the ids on the row itself stay Sonarr's.
    assert file["series_id"] == 42
    assert file["episode_ids"] == [101]


def test_queues_resolves_multi_episode_label(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id, episode_ids=[101, 102])
    _make_job(session_factory, file_id, status="quarantine")

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/queues/quarantine")

    file = response.json()["items"][0]["file"]
    assert file["episode_label"] == "S01E01-E02"


def test_queues_falls_back_to_raw_id_label_when_maparr_unavailable(app):
    app.state.maparr = UnreachableMaparr()
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    _make_job(session_factory, file_id, status="quarantine")

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/queues/quarantine")

    assert response.status_code == 200
    file = response.json()["items"][0]["file"]
    assert file["series_title"] is None
    # Named in the id space it is actually in, rather than a bare number or
    # a half-resolved SxxEyy.
    assert file["episode_label"] == "episode 101"
    assert file["episode_tvdb_ids"] is None
    # raw ids are still present for the frontend's fallback rendering.
    assert file["series_id"] == 42
    assert file["episode_ids"] == [101]


def test_queues_falls_back_to_raw_id_label_when_maparr_lacks_the_episode(app):
    app.state.maparr = stub_maparr(episodes=[maparr_ep(102, 1, 2, "Second")])  # not 101
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    _make_job(session_factory, file_id, status="quarantine")

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/queues/quarantine")

    file = response.json()["items"][0]["file"]
    assert file["series_title"] == "Test Show"  # the show resolved, the episode didn't
    assert file["episode_label"] == "episode 101"
    assert file["episode_tvdb_ids"] is None


def test_queues_raw_id_fallback_names_every_episode_of_a_multi_episode_file(app):
    app.state.maparr = UnreachableMaparr()
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id, episode_ids=[101, 102])
    _make_job(session_factory, file_id, status="quarantine")

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/queues/quarantine")

    file = response.json()["items"][0]["file"]
    assert file["episode_label"] == "episode 101, episode 102"


def test_queues_one_maparr_lookup_per_distinct_series_and_episode_per_page(app):
    calls: list[tuple] = []
    stub = stub_maparr()
    stub.find_shows = _counting(stub.find_shows, calls, "show")
    stub.find_episodes = _counting(stub.find_episodes, calls, "episode")
    app.state.maparr = stub
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    for i in range(3):
        # all series_id=42, all claiming Sonarr episode 101
        file_id = _make_file(session_factory, instance_id, episode_file_id=9800 + i)
        _make_job(session_factory, file_id, status="quarantine")

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/queues/quarantine")

    assert len(response.json()["items"]) == 3
    # Three rows, one series and one episode between them: one lookup each.
    assert calls == [("show",), ("episode",)]


def test_queues_invalid_status_400(app):
    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/queues/not-a-status")
    assert response.status_code == 400


@respx.mock
def test_queues_echoes_page_size(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    _make_job(session_factory, file_id, status="quarantine")

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/queues/quarantine", params={"page_size": 5})

    assert response.json()["page_size"] == 5


@respx.mock
def test_queues_includes_instance_name(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    _make_job(session_factory, file_id, status="quarantine")

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/queues/quarantine")

    assert response.json()["items"][0]["instance"] == "main"


@respx.mock
def test_queues_instance_filter(app):
    session_factory = _session_factory(app)
    instance_a = _make_instance(session_factory, name="a")
    instance_b = _make_instance(session_factory, name="b")
    file_a = _make_file(session_factory, instance_a, episode_file_id=1)
    file_b = _make_file(session_factory, instance_b, episode_file_id=2)
    job_a = _make_job(session_factory, file_a, status="quarantine")
    _make_job(session_factory, file_b, status="quarantine")

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/queues/quarantine", params={"instance": "a"})

    body = response.json()
    assert body["total"] == 1
    assert body["items"][0]["job_id"] == job_a
    assert body["items"][0]["instance"] == "a"


@respx.mock
def test_queues_sort_created_at_ascending(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    ids = []
    for i in range(3):
        file_id = _make_file(session_factory, instance_id, episode_file_id=9100 + i)
        job_id = _make_job(session_factory, file_id, status="quarantine")
        with session_factory() as session:
            job = session.get(Job, job_id)
            job.created_at = datetime(2026, 1, 1, tzinfo=UTC).replace(hour=i)
            session.commit()
        ids.append(job_id)

    with TestClient(app) as client:
        response = client.get(
            f"{API_PREFIX}/queues/quarantine", params={"sort": "created_at", "dir": "asc"}
        )

    body = response.json()
    assert [item["job_id"] for item in body["items"]] == ids


@respx.mock
def test_queues_sort_confidence_desc_nulls_last(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_low = _make_file(session_factory, instance_id, episode_file_id=9200)
    file_high = _make_file(session_factory, instance_id, episode_file_id=9201)
    file_none = _make_file(session_factory, instance_id, episode_file_id=9202)
    job_low = _make_job(session_factory, file_low, status="quarantine")
    job_high = _make_job(session_factory, file_high, status="quarantine")
    job_none = _make_job(session_factory, file_none, status="quarantine")
    _make_verdict(session_factory, job_low, s_claimed=0.2)
    _make_verdict(session_factory, job_high, s_claimed=0.9)
    # job_none gets no verdict row at all -> s_claimed is null via the
    # correlated subquery, must sort after every scored job regardless of dir.

    with TestClient(app) as client:
        desc = client.get(f"{API_PREFIX}/queues/quarantine", params={"sort": "confidence", "dir": "desc"})
        asc = client.get(f"{API_PREFIX}/queues/quarantine", params={"sort": "confidence", "dir": "asc"})

    assert [item["job_id"] for item in desc.json()["items"]] == [job_high, job_low, job_none]
    assert [item["job_id"] for item in asc.json()["items"]] == [job_low, job_high, job_none]


@respx.mock
def test_queues_sort_series(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_a = _make_file(session_factory, instance_id, episode_file_id=9300, series_id=10)
    file_b = _make_file(session_factory, instance_id, episode_file_id=9301, series_id=30)
    file_c = _make_file(session_factory, instance_id, episode_file_id=9302, series_id=20)
    job_a = _make_job(session_factory, file_a, status="quarantine")
    job_b = _make_job(session_factory, file_b, status="quarantine")
    job_c = _make_job(session_factory, file_c, status="quarantine")

    with TestClient(app) as client:
        asc = client.get(f"{API_PREFIX}/queues/quarantine", params={"sort": "series", "dir": "asc"})
        desc = client.get(f"{API_PREFIX}/queues/quarantine", params={"sort": "series", "dir": "desc"})

    assert [item["job_id"] for item in asc.json()["items"]] == [job_a, job_c, job_b]
    assert [item["job_id"] for item in desc.json()["items"]] == [job_b, job_c, job_a]


@respx.mock
def test_queues_sort_instance(app):
    session_factory = _session_factory(app)
    instance_a = _make_instance(session_factory, name="alpha")
    instance_b = _make_instance(session_factory, name="beta")
    file_a = _make_file(session_factory, instance_a, episode_file_id=9400)
    file_b = _make_file(session_factory, instance_b, episode_file_id=9401)
    job_a = _make_job(session_factory, file_a, status="quarantine")
    job_b = _make_job(session_factory, file_b, status="quarantine")

    with TestClient(app) as client:
        asc = client.get(f"{API_PREFIX}/queues/quarantine", params={"sort": "instance", "dir": "asc"})
        desc = client.get(f"{API_PREFIX}/queues/quarantine", params={"sort": "instance", "dir": "desc"})

    assert [item["job_id"] for item in asc.json()["items"]] == [job_a, job_b]
    assert [item["job_id"] for item in desc.json()["items"]] == [job_b, job_a]


@respx.mock
def test_queues_sort_episode(app):
    # "episode" sorts by the file's first raw Sonarr episode id (see
    # QUEUE_SORT_FIELDS's `episode` comment) — not resolved episode
    # number, a deliberate, documented deviation.
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_a = _make_file(session_factory, instance_id, episode_file_id=9310, episode_ids=[10])
    file_b = _make_file(session_factory, instance_id, episode_file_id=9311, episode_ids=[30])
    file_c = _make_file(session_factory, instance_id, episode_file_id=9312, episode_ids=[20])
    job_a = _make_job(session_factory, file_a, status="quarantine")
    job_b = _make_job(session_factory, file_b, status="quarantine")
    job_c = _make_job(session_factory, file_c, status="quarantine")

    with TestClient(app) as client:
        asc = client.get(f"{API_PREFIX}/queues/quarantine", params={"sort": "episode", "dir": "asc"})
        desc = client.get(f"{API_PREFIX}/queues/quarantine", params={"sort": "episode", "dir": "desc"})

    assert [item["job_id"] for item in asc.json()["items"]] == [job_a, job_c, job_b]
    assert [item["job_id"] for item in desc.json()["items"]] == [job_b, job_c, job_a]


@respx.mock
def test_queues_sort_file(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_a = _make_file(session_factory, instance_id, episode_file_id=9320, sonarr_path="/tv/Alpha/S01E01.mkv")
    file_b = _make_file(session_factory, instance_id, episode_file_id=9321, sonarr_path="/tv/Charlie/S01E01.mkv")
    file_c = _make_file(session_factory, instance_id, episode_file_id=9322, sonarr_path="/tv/Bravo/S01E01.mkv")
    job_a = _make_job(session_factory, file_a, status="quarantine")
    job_b = _make_job(session_factory, file_b, status="quarantine")
    job_c = _make_job(session_factory, file_c, status="quarantine")

    with TestClient(app) as client:
        asc = client.get(f"{API_PREFIX}/queues/quarantine", params={"sort": "file", "dir": "asc"})
        desc = client.get(f"{API_PREFIX}/queues/quarantine", params={"sort": "file", "dir": "desc"})

    assert [item["job_id"] for item in asc.json()["items"]] == [job_a, job_c, job_b]
    assert [item["job_id"] for item in desc.json()["items"]] == [job_b, job_c, job_a]


@respx.mock
def test_queues_sort_outcome_nulls_last(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_low = _make_file(session_factory, instance_id, episode_file_id=9330)
    file_high = _make_file(session_factory, instance_id, episode_file_id=9331)
    file_none = _make_file(session_factory, instance_id, episode_file_id=9332)
    job_low = _make_job(session_factory, file_low, status="quarantine")
    job_high = _make_job(session_factory, file_high, status="quarantine")
    job_none = _make_job(session_factory, file_none, status="quarantine")
    _make_verdict(session_factory, job_low, outcome="quarantine")
    _make_verdict(session_factory, job_high, outcome="remediated")
    # job_none: no verdict row -> null outcome via the correlated
    # subquery, sorts after every job with a verdict regardless of dir.

    with TestClient(app) as client:
        asc = client.get(f"{API_PREFIX}/queues/quarantine", params={"sort": "outcome", "dir": "asc"})
        desc = client.get(f"{API_PREFIX}/queues/quarantine", params={"sort": "outcome", "dir": "desc"})

    # "quarantine" < "remediated" lexically.
    assert [item["job_id"] for item in asc.json()["items"]] == [job_low, job_high, job_none]
    assert [item["job_id"] for item in desc.json()["items"]] == [job_high, job_low, job_none]


@respx.mock
def test_queues_order_is_deterministic_under_ties(app):
    """P0 regression. Root cause of "clicked E20's row, opened E01's job":
    GET /queues/{status}'s ORDER BY had no secondary/tiebreak key, so jobs
    tied on the sort column (very possible on updated_at/created_at/
    confidence/series/instance) came back in whatever order the DB engine's
    query plan happened to visit them — an implementation detail, not a
    guarantee, that a later *identical* request (e.g. App.tsx's debounced
    refetch after an unrelated SSE `job_update`) is not promised to
    reproduce. When the tied group's order silently flips between the
    user's initial render and a refetch, a row's on-screen position points
    at a different job than a moment before, with no visible reorder to
    warn the user before they click. Fix: every sort field now gets a
    deterministic `Job.id` tiebreak, so identical query params always
    return identical ordering regardless of unrelated writes elsewhere."""
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    tied_at = datetime(2026, 1, 1, tzinfo=UTC)
    ids = []
    for i in range(4):
        file_id = _make_file(session_factory, instance_id, episode_file_id=9500 + i)
        job_id = _make_job(session_factory, file_id, status="quarantine")
        with session_factory() as session:
            job = session.get(Job, job_id)
            job.updated_at = tied_at  # exact tie across all 4 jobs
            session.commit()
        ids.append(job_id)

    with TestClient(app) as client:
        first = client.get(f"{API_PREFIX}/queues/quarantine")
        # An unrelated write lands between the initial render and a
        # debounced SSE-triggered refetch of the identical query.
        other_file = _make_file(session_factory, instance_id, episode_file_id=9599)
        _make_job(session_factory, other_file, status="pending")
        second = client.get(f"{API_PREFIX}/queues/quarantine")

    first_ids = [item["job_id"] for item in first.json()["items"]]
    second_ids = [item["job_id"] for item in second.json()["items"]]
    # dir defaults to desc -> tiebreak is Job.id desc among the tied group.
    assert first_ids == second_ids == list(reversed(ids))


@respx.mock
def test_click_after_sse_refetch_still_opens_correct_job(app):
    """P0 regression, literal reproduction of the reported bug: sort the
    queue, note which job a given row holds, simulate the debounced
    SSE-triggered refetch that follows an unrelated job update, then
    "click" that same row again (re-fetch the queue, read the row's
    job_id, then GET that job's detail exactly as InspectModal does) — it
    must resolve to the SAME job every time, never one that silently slid
    into that position because of an unstable tiebreak."""
    mock_sonarr_series()
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    tied_at = datetime(2026, 1, 1, tzinfo=UTC)
    e01_file = _make_file(session_factory, instance_id, episode_file_id=9601, episode_ids=[1])
    e20_file = _make_file(session_factory, instance_id, episode_file_id=9620, episode_ids=[20])
    e01_job = _make_job(session_factory, e01_file, status="quarantine")
    e20_job = _make_job(session_factory, e20_file, status="quarantine")
    for job_id in (e01_job, e20_job):
        with session_factory() as session:
            job = session.get(Job, job_id)
            job.updated_at = tied_at
            session.commit()

    with TestClient(app) as client:
        initial = client.get(f"{API_PREFIX}/queues/quarantine").json()
        # The row the user is about to click: whichever position e20_job holds.
        row_index = next(i for i, item in enumerate(initial["items"]) if item["job_id"] == e20_job)

        # Simulate an SSE `job_update` for a different, unrelated job,
        # triggering App.tsx's debounced refetch of this exact same query.
        other_file = _make_file(session_factory, instance_id, episode_file_id=9699)
        _make_job(session_factory, other_file, status="pending")
        refetched = client.get(f"{API_PREFIX}/queues/quarantine").json()

        clicked_job_id = refetched["items"][row_index]["job_id"]
        assert clicked_job_id == e20_job, "same row must still hold E20's job after the SSE-triggered refetch"

        modal = client.get(f"{API_PREFIX}/jobs/{clicked_job_id}").json()

    assert modal["job"]["id"] == e20_job
    assert modal["file"]["episode_ids"] == [20]
    assert e01_job != e20_job


# -- job detail / assets -----------------------------------------------------


@respx.mock
def test_job_detail_includes_plugin_results_and_verdict(app):
    mock_sonarr_series()
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")
    with session_factory() as session:
        session.add(
            PluginResultRow(
                job_id=job_id,
                plugin_name="whisper-subs",
                plugin_version="1.0",
                status="ok",
                candidates=[],
                normalized=[{"kind": "in_series", "episode_ids": [101]}],
                input_fingerprint="fp1",
            )
        )
        session.commit()
    _make_verdict(session_factory, job_id, s_claimed=0.5, outcome="quarantine")

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}")

    assert response.status_code == 200
    body = response.json()
    assert body["job"]["id"] == job_id
    assert body["instance"] == "main"
    assert body["file"]["series_id"] == 42
    assert len(body["plugin_results"]) == 1
    assert body["plugin_results"][0]["normalized"] == [{"kind": "in_series", "episode_ids": [101]}]
    assert body["verdict"]["outcome"] == "quarantine"
    assert body["verdict"]["dupe_info"] is None
    assert body["frame_hash_present"] is False


@respx.mock
def test_job_detail_report_tree_from_verdict_ruling(app):
    mock_sonarr_series()
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")
    ok_child = NodeReport(
        node_path="court[0].hears[0]",
        plugin="whisper-subs",
        kind="expert",
        status="ok",
        candidates=[
            CandidateScore(key=InSeriesCandidate(episode_ids=frozenset({101})), confidence=0.8)
        ],
    )
    skipped_child = NodeReport(
        node_path="court[0].hears[1]",
        plugin="subs-llm",
        kind="expert",
        status="skipped",
    )
    root = NodeReport(
        node_path="court[0]",
        plugin="logodds",
        kind="judge",
        status="ok",
        candidates=[
            CandidateScore(key=InSeriesCandidate(episode_ids=frozenset({101})), confidence=0.8)
        ],
        children=[ok_child, skipped_child],
    )
    ruling = root.model_dump(mode="json")
    _make_verdict(session_factory, job_id, outcome="quarantine", ruling=ruling)

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}")

    body = response.json()
    tree = body["report_tree"]
    assert tree["plugin"] == "logodds"
    assert tree["status"] == "ok"
    assert tree["candidates"][0]["confidence"] == 0.8
    statuses = {child["status"] for child in tree["children"]}
    assert "skipped" in statuses
    assert tree == ruling


@respx.mock
def test_job_detail_report_tree_null_when_no_verdict(app):
    mock_sonarr_series()
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}")

    assert response.json()["report_tree"] is None


@respx.mock
def test_job_detail_report_tree_null_when_verdict_has_no_ruling(app):
    mock_sonarr_series()
    # Human-sourced verdicts never ran a court, so `ruling` stays None.
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")
    _make_verdict(session_factory, job_id, outcome="matched", source="human")

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}")

    assert response.json()["report_tree"] is None


@respx.mock
def test_job_detail_plugin_results_include_node_fields(app):
    mock_sonarr_series()
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")
    with session_factory() as session:
        session.add(
            PluginResultRow(
                job_id=job_id,
                plugin_name="whisper-subs",
                plugin_version="1.0",
                status="ok",
                candidates=[],
                normalized=[{"kind": "in_series", "episode_ids": [101]}],
                input_fingerprint="fp1",
                node_path="court[0].hears[0]",
                parent_path="court[0]",
                node_label="whisper",
                node_config_fingerprint="cfg1",
                duration_s=1.5,
                tokens_in=10,
                tokens_out=20,
                cost=0.01,
                provider="openai",
                model="gpt-test",
            )
        )
        session.commit()

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}")

    row = response.json()["plugin_results"][0]
    assert row["node_path"] == "court[0].hears[0]"
    assert row["parent_path"] == "court[0]"
    assert row["node_label"] == "whisper"
    assert row["node_config_fingerprint"] == "cfg1"
    assert row["duration_s"] == 1.5
    assert row["tokens_in"] == 10
    assert row["tokens_out"] == 20
    assert row["cost"] == 0.01
    assert row["provider"] == "openai"
    assert row["model"] == "gpt-test"


@respx.mock
def test_job_detail_includes_external_ids_and_show_id_from_maparr(app):
    mock_sonarr_series()
    app.state.maparr = stub_maparr()
    app.state.maparr.show_doc.update(
        {
            "title": "Breaking Bad",
            "alt": {
                "tvdb": {"id": 81189},
                "imdb": {"id": "tt0903747"},
                "tmdb": {"id": 1396},
                "sonarr": {"main": {"id": 42}},
            },
        }
    )
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}")

    assert response.status_code == 200
    body = response.json()
    # ids and title from maparr's `alt`; only the Sonarr UI deep link,
    # which needs Sonarr's own title slug, still comes from Sonarr.
    assert body["external_ids"] == {
        "title": "Breaking Bad",
        "tvdb_id": 81189,
        "imdb_id": "tt0903747",
        "tmdb_id": 1396,
        "sonarr_url": f"{BASE_URL}/series/test-show",
    }
    assert body["maparr_show_id"] == MAPARR_SHOW_ID


@respx.mock
def test_job_detail_sonarr_url_null_when_sonarr_fails(app):
    respx.get(f"{BASE_URL}/api/v3/series/42").mock(return_value=httpx.Response(500, json={}))
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}")

    assert response.status_code == 200
    external_ids = response.json()["external_ids"]
    # Sonarr being unreachable costs the deep link, not the ids around it.
    assert external_ids["sonarr_url"] is None
    assert external_ids["tvdb_id"] == 123456


def test_job_detail_external_ids_null_when_maparr_does_not_know_the_series(app):
    app.state.maparr = stub_maparr(series_id=999)  # not Sonarr series 42
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}")

    assert response.status_code == 200
    body = response.json()
    assert body["external_ids"] is None
    assert body["maparr_show_id"] is None


def test_job_detail_external_ids_null_when_maparr_unavailable(app):
    app.state.maparr = UnreachableMaparr()
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}")

    # maparr being down degrades the labels, never the endpoint.
    assert response.status_code == 200
    body = response.json()
    assert body["external_ids"] is None
    assert body["maparr_show_id"] is None
    assert body["claimed_episode_ids"] == []
    assert body["episode_labels"] == {}
    assert body["series_episodes"] == []


def test_job_detail_claimed_episode_ids_are_maparr_ids(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id, episode_ids=[101, 102])
    job_id = _make_job(session_factory, file_id, status="quarantine")

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}")

    body = response.json()
    assert body["claimed_episode_ids"] == [9101, 9102]
    # the file keeps Sonarr's ids; the two spaces never mix.
    assert body["file"]["episode_ids"] == [101, 102]


@respx.mock
def test_job_detail_includes_dupe_info(app):
    mock_sonarr_series()
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")
    dupe_info = {"duplicate_of_file_id": 999, "similarity": 0.95, "sonarr_path": "/tv/Other/S01E01.mkv"}
    _make_verdict(session_factory, job_id, outcome="quarantine", dupe_info=dupe_info)

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}")

    assert response.json()["verdict"]["dupe_info"] == dupe_info


@respx.mock
def test_job_detail_verdict_apply_at_defaults_null(app):
    mock_sonarr_series()
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")
    _make_verdict(session_factory, job_id, outcome="quarantine")

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}")

    assert response.json()["verdict"]["apply_at"] is None


@respx.mock
def test_job_detail_verdict_apply_at_round_trips(app):
    mock_sonarr_series()
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")
    apply_at = "2026-08-04T00:00:00+00:00"
    _make_verdict(session_factory, job_id, outcome="quarantine", apply_at=apply_at)

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}")

    assert response.json()["verdict"]["apply_at"] == apply_at


@respx.mock
def test_job_detail_includes_frame_hash_and_phash_corpus(app):
    mock_sonarr_series()
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")
    with session_factory() as session:
        frame_hash = FrameHash(
            file_id=file_id, algo="phash", version=1, timestamps=[0.5, 1.5], hashes=["a", "b"]
        )
        session.add(frame_hash)
        session.commit()
        session.add(
            PhashCorpusEntry(
                frame_hash_id=frame_hash.id,
                external_ids={},
                episode_ids=[1],
                confidence=0.97,
                source="auto",
            )
        )
        session.commit()

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}")

    body = response.json()
    assert body["frame_hash"] == {"algo": "phash", "version": 1, "n_frames": 2}
    assert body["phash_corpus"] == {"confidence": 0.97, "source": "auto"}


@respx.mock
def test_job_detail_frame_hash_and_phash_corpus_null_when_absent(app):
    mock_sonarr_series()
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}")

    body = response.json()
    assert body["frame_hash"] is None
    assert body["phash_corpus"] is None


def test_job_detail_404_unknown(app):
    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/999999")
    assert response.status_code == 404


# -- episode_labels (P0.5) ----------------------------------------------


def test_job_detail_episode_labels_resolves_claimed_proposed_and_candidate_ids(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id, episode_ids=[101])
    job_id = _make_job(session_factory, file_id, status="quarantine")
    with session_factory() as session:
        session.add(
            PluginResultRow(
                job_id=job_id,
                plugin_name="whisper-subs",
                plugin_version="1.0",
                status="ok",
                candidates=[],
                normalized=[{"kind": "in_series", "episode_ids": [9103]}],
                input_fingerprint="fp1",
            )
        )
        session.commit()
    _make_verdict(
        session_factory, job_id, s_claimed=0.1, s_alt=0.9, outcome="quarantine",
        proposed_action={"kind": "remap", "target_episode_ids": [9102]},
        claimed_episode_ids=[9101],
    )

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}")

    labels = response.json()["episode_labels"]
    # the resolved claim, the proposed remap target, and the expert's
    # in-series candidate all resolve — not just the claimed one. Keyed by
    # maparr id, with the numbers and tvdb id read from `alt.tvdb`.
    assert set(labels) == {"9101", "9102", "9103"}
    assert labels["9101"] == {
        "id": 9101, "season": 1, "episode": 1, "title": "Pilot", "tvdb_id": 509101
    }
    assert labels["9102"] == {
        "id": 9102, "season": 1, "episode": 2, "title": "Second", "tvdb_id": 509102
    }


def test_job_detail_does_not_label_a_pre_v2_proposals_sonarr_ids(app):
    """No `claimed_episode_ids` means the proposal's targets are Sonarr ids;
    9102 here would collide with a maparr id and label the wrong episode."""
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id, episode_ids=[101])
    job_id = _make_job(session_factory, file_id, status="quarantine")
    _make_verdict(
        session_factory, job_id,
        proposed_action={"kind": "remap", "target_episode_ids": [9102]},
    )

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}")

    assert "9102" not in response.json()["episode_labels"]


def test_job_detail_episode_labels_empty_when_maparr_lacks_the_show(app):
    app.state.maparr = stub_maparr(series_id=999)
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}")

    assert response.status_code == 200
    body = response.json()
    assert body["episode_labels"] == {}
    # The claim is read out of the same listing, so it cannot come back
    # with ids that have no label.
    assert body["claimed_episode_ids"] == []


# -- series_episodes (inspect v3 episode picker) -------------------------


def test_job_detail_series_episodes_is_the_whole_show_in_maparr_order(app):
    # Deliberately not in (season, episode) order: aired order is maparr's
    # to decide, and the route must not re-sort it.
    app.state.maparr = stub_maparr(
        episodes=[
            maparr_ep(201, 2, 1, "S2E1"),
            maparr_ep(101, 1, 1, "Pilot"),
            maparr_ep(102, 1, 2, "Second"),
        ]
    )
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id, episode_ids=[101])
    job_id = _make_job(session_factory, file_id, status="quarantine")

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}")

    body = response.json()
    # episode_labels stays filtered to referenced ids (just the resolved
    # claim here)...
    assert set(body["episode_labels"].keys()) == {"9101"}
    # ...but series_episodes lists every episode maparr holds for the show,
    # in the order maparr listed them.
    assert body["series_episodes"] == [
        {"id": 9201, "season": 2, "episode": 1, "title": "S2E1", "tvdb_id": 509201},
        {"id": 9101, "season": 1, "episode": 1, "title": "Pilot", "tvdb_id": 509101},
        {"id": 9102, "season": 1, "episode": 2, "title": "Second", "tvdb_id": 509102},
    ]


def test_job_detail_series_episodes_empty_when_maparr_lacks_the_show(app):
    app.state.maparr = stub_maparr(series_id=999)
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}")

    assert response.status_code == 200
    assert response.json()["series_episodes"] == []


# -- embedded subs / reference subtitles (three-way text comparison) -----


@respx.mock
def test_job_detail_embedded_subs_payload_parses_srt_from_disk(app, tmp_path):
    mock_sonarr_series()
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")
    srt_path = tmp_path / "embedded.en.srt"
    srt_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello embedded\n", encoding="utf-8")
    with session_factory() as session:
        session.add(
            Asset(
                file_id=file_id, type="subs", path=str(srt_path),
                tool_meta={"language": "en", "codec_name": "subrip"}, input_fingerprint="fp",
            )
        )
        session.commit()

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}")

    subs_asset = next(a for a in response.json()["assets"] if a["type"] == "subs")
    assert subs_asset["payload"] == {
        "cues": [{"start_s": 0.0, "text": "Hello embedded"}],
        "language": "en",
    }


@respx.mock
def test_job_detail_embedded_subs_payload_null_for_image_sub_codec(app, tmp_path):
    """PGS/VobSub subs have no text to parse — payload stays null rather
    than erroring on binary content."""
    mock_sonarr_series()
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")
    sup_path = tmp_path / "embedded.sup"
    sup_path.write_bytes(b"\x00\x01binary")
    with session_factory() as session:
        session.add(
            Asset(file_id=file_id, type="subs", path=str(sup_path), tool_meta={}, input_fingerprint="fp")
        )
        session.commit()

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}")

    subs_asset = next(a for a in response.json()["assets"] if a["type"] == "subs")
    assert subs_asset["payload"] is None


def test_job_detail_reference_subtitles_from_whisper_subs_evidence(app, tmp_path):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")
    ref_path = tmp_path / "ref.S01E01.srt"
    ref_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello reference\n", encoding="utf-8")
    with session_factory() as session:
        session.add(
            PluginResultRow(
                job_id=job_id,
                plugin_name="whisper-subs",
                plugin_version="1.0",
                status="ok",
                candidates=[
                    {
                        "confidence": 0.9,
                        "ident": {"series": "claimed", "episode_ids": [9101]},
                        "evidence": {"refsub_path": str(ref_path), "refsub_language": "en"},
                    }
                ],
                normalized=[{"kind": "in_series", "episode_ids": [9101]}],
                input_fingerprint="fp1",
            )
        )
        session.commit()

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}")

    tracks = response.json()["reference_subtitles"]
    # `episode_ids` is the candidate's own ident, verbatim — maparr ids,
    # nothing resolved — and the label is named from the same documents
    # `episode_labels` is built from.
    assert tracks == [
        {
            "label": "S01E01",
            "language": "en",
            "cues": [{"start_s": 0.0, "text": "Hello reference"}],
            "episode_ids": [9101],
        }
    ]


@respx.mock
def test_job_detail_reference_subtitles_empty_when_no_whisper_subs_evidence(app):
    mock_sonarr_series()
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}")

    assert response.json()["reference_subtitles"] == []


# -- datapack -------------------------------------------------------------


@respx.mock
def test_job_datapack_is_attachment_with_full_bundle(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")
    _make_verdict(session_factory, job_id, s_claimed=0.2, outcome="quarantine")
    _make_verdict(session_factory, job_id, s_claimed=0.9, outcome="matched")  # 2nd verdict = history

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}/datapack")

    assert response.status_code == 200
    assert response.headers["content-disposition"] == f'attachment; filename="impostarr-job-{job_id}-datapack.json"'
    body = response.json()
    assert body["job"]["id"] == job_id
    assert body["file"]["sonarr_path"] == "/tv/Show/S01E01.mkv"  # paths are NOT redacted
    assert [v["outcome"] for v in body["verdicts"]] == ["quarantine", "matched"]  # full history, not just latest
    assert body["app_version"]


def test_job_datapack_404_unknown(app):
    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/999999/datapack")
    assert response.status_code == 404


@respx.mock
def test_job_datapack_log_excerpt_scoped_to_job_timeframe(app, caplog):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")
    with session_factory() as session:
        job = session.get(Job, job_id)
        job.created_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        job.updated_at = datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC)
        session.commit()

    buffer = app.state.log_buffer
    buffer._buffer.append({"ts": "2025-12-31T00:00:00+00:00", "level": "INFO", "logger": "x", "message": "before window", "exc": None})
    buffer._buffer.append({"ts": "2026-01-01T00:02:00+00:00", "level": "INFO", "logger": "x", "message": "inside window", "exc": None})
    buffer._buffer.append({"ts": "2026-02-01T00:00:00+00:00", "level": "INFO", "logger": "x", "message": "after window", "exc": None})

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}/datapack")

    messages = [r["message"] for r in response.json()["log_excerpt"]]
    assert messages == ["inside window"]


def test_job_asset_json_payload(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id)
    with session_factory() as session:
        asset = Asset(
            file_id=file_id, type="transcript", path=None,
            payload={"segments": [], "language": "en"}, input_fingerprint="fp",
        )
        session.add(asset)
        session.commit()
        asset_id = asset.id

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}/assets/{asset_id}")

    assert response.status_code == 200
    assert response.json() == {"segments": [], "language": "en"}


def test_job_asset_file_response(app, tmp_path):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id)
    thumb = tmp_path / "frame0.jpg"
    thumb.write_bytes(b"\xff\xd8\xff\xe0fakejpeg")
    with session_factory() as session:
        asset = Asset(
            file_id=file_id, type="frames", path=str(thumb), input_fingerprint="fp",
        )
        session.add(asset)
        session.commit()
        asset_id = asset.id

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_id}/assets/{asset_id}")

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.content == b"\xff\xd8\xff\xe0fakejpeg"


def test_job_asset_404_not_belonging(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id_a = _make_file(session_factory, instance_id, episode_file_id=1)
    file_id_b = _make_file(session_factory, instance_id, episode_file_id=2)
    job_a = _make_job(session_factory, file_id_a)
    with session_factory() as session:
        asset = Asset(file_id=file_id_b, type="probe", payload={"x": 1}, input_fingerprint="fp")
        session.add(asset)
        session.commit()
        asset_id = asset.id

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/jobs/{job_a}/assets/{asset_id}")

    assert response.status_code == 404


# -- verdict ------------------------------------------------------------


def test_verdict_is_claimed_matches_and_writes_phash_corpus(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id, episode_ids=[101])
    job_id = _make_job(session_factory, file_id, status="quarantine")
    _make_verdict(session_factory, job_id, outcome="quarantine")
    with session_factory() as session:
        session.add(
            FrameHash(file_id=file_id, algo="phash", version=1, timestamps=[0.5], hashes=["abc"])
        )
        session.commit()

    with TestClient(app) as client:
        response = client.post(f"{API_PREFIX}/jobs/{job_id}/verdict", json={"verdict": "is_claimed"})

    assert response.status_code == 200
    body = response.json()
    assert body["job_status"] == "matched"

    assert _get_job(session_factory, job_id).status == "matched"
    with session_factory() as session:
        human_verdicts = session.execute(
            select(Verdict).where(Verdict.job_id == job_id, Verdict.source == "human")
        ).scalars().all()
        assert len(human_verdicts) == 1
        assert human_verdicts[0].outcome == "matched"
        assert human_verdicts[0].s_claimed == 1.0
        # the claim the verdict was cast against, in maparr's ids.
        assert human_verdicts[0].claimed_episode_ids == [9101]

        corpus_entries = session.execute(select(PhashCorpusEntry)).scalars().all()
        assert len(corpus_entries) == 1
        assert corpus_entries[0].confidence == 1.0
        assert corpus_entries[0].source == "human"
        # Same row shape the pipeline's auto write produces: maparr ids
        # plus the portability snapshot of the episode's other ids.
        assert corpus_entries[0].episode_ids == [9101]
        assert corpus_entries[0].external_ids == {"tvdb": 509101}


def test_verdict_is_claimed_with_no_frame_hash_writes_no_corpus_entry(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id, episode_ids=[101])
    job_id = _make_job(session_factory, file_id, status="quarantine")
    _make_verdict(session_factory, job_id, outcome="quarantine")

    with TestClient(app) as client:
        response = client.post(f"{API_PREFIX}/jobs/{job_id}/verdict", json={"verdict": "is_claimed"})

    assert response.status_code == 200
    assert response.json()["job_status"] == "matched"
    with session_factory() as session:
        corpus_entries = session.execute(select(PhashCorpusEntry)).scalars().all()
        assert corpus_entries == []


def test_verdict_on_active_job_409(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="pending")
    with session_factory() as session:
        job = session.get(Job, job_id)
        claim_next(session, "worker-1")
        assert job.status == "active"

    with TestClient(app) as client:
        response = client.post(f"{API_PREFIX}/jobs/{job_id}/verdict", json={"verdict": "ignore"})

    assert response.status_code == 409


@pytest.mark.parametrize(
    "body",
    [
        {"verdict": "is_claimed"},
        {"verdict": "is_other", "ident": {"episode_ids": [9102]}},
        {"verdict": "ignore"},
    ],
    ids=["is_claimed", "is_other", "ignore"],
)
def test_verdict_on_hold_job_409(app, body):
    # Regression: the 409 gate must allowlist {quarantine, inconclusive},
    # not blocklist {active, pending} — a blocklist lets `hold` jobs
    # through, where is_claimed would leave the job stuck in `hold` with an
    # orphaned matched-verdict, and is_other/ignore would force
    # hold -> quarantine/inconclusive via the unfenced direct status write,
    # bypassing jobs.py's transition table entirely.
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="hold")

    with TestClient(app) as client:
        response = client.post(f"{API_PREFIX}/jobs/{job_id}/verdict", json=body)

    assert response.status_code == 409
    assert _get_job(session_factory, job_id).status == "hold"
    with session_factory() as session:
        verdicts = session.execute(select(Verdict).where(Verdict.job_id == job_id)).scalars().all()
        assert verdicts == []


def test_verdict_ignore_sets_inconclusive(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")
    _make_verdict(session_factory, job_id)

    with TestClient(app) as client:
        response = client.post(f"{API_PREFIX}/jobs/{job_id}/verdict", json={"verdict": "ignore"})

    assert response.status_code == 200
    assert response.json()["job_status"] == "inconclusive"
    assert _get_job(session_factory, job_id).status == "inconclusive"


def test_verdict_is_other_returns_proposed_remap(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id, episode_ids=[101])
    job_id = _make_job(session_factory, file_id, status="quarantine")
    _make_verdict(session_factory, job_id)

    with TestClient(app) as client:
        response = client.post(
            f"{API_PREFIX}/jobs/{job_id}/verdict",
            json={"verdict": "is_other", "ident": {"episode_ids": [9102]}},
        )

    assert response.status_code == 200
    body = response.json()
    # The ids the human picked, stored and proposed verbatim: nothing on
    # this path resolves a number.
    assert body["proposed_remap"] == {"kind": "remap", "target_episode_ids": [9102]}
    assert _get_job(session_factory, job_id).status == "quarantine"
    with session_factory() as session:
        verdict = session.execute(
            select(Verdict).where(Verdict.job_id == job_id, Verdict.source == "human")
        ).scalars().one()
        assert verdict.human_ident == {"episode_ids": [9102]}
        assert verdict.claimed_episode_ids == [9101]


def test_verdict_409_when_maparr_does_not_know_the_claim(app):
    """A verdict is a durable record of what a human said about a specific
    claim, so a claim that can't be stated in maparr's ids is refused —
    and the job is left exactly where it was, with no verdict row."""
    app.state.maparr = stub_maparr(episodes=[maparr_ep(102, 1, 2, "Second")])  # not 101
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id, episode_ids=[101])
    job_id = _make_job(session_factory, file_id, status="quarantine")

    with TestClient(app) as client:
        response = client.post(f"{API_PREFIX}/jobs/{job_id}/verdict", json={"verdict": "ignore"})

    assert response.status_code == 409
    assert "101" in response.json()["detail"]
    assert _get_job(session_factory, job_id).status == "quarantine"
    with session_factory() as session:
        assert session.execute(select(Verdict).where(Verdict.job_id == job_id)).scalars().all() == []


def test_verdict_409_when_maparr_unavailable(app):
    app.state.maparr = UnreachableMaparr()
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")

    with TestClient(app) as client:
        response = client.post(f"{API_PREFIX}/jobs/{job_id}/verdict", json={"verdict": "ignore"})

    assert response.status_code == 409
    assert _get_job(session_factory, job_id).status == "quarantine"


def test_verdict_double_submission_second_409s_single_verdict_row(app):
    # End-to-end regression for the fenced status-transition-before-verdict-
    # write ordering: a double submission against the same job (e.g. a
    # double-click, or a genuine race — exercised directly against
    # jobs.set_status_checked in tests/test_jobs.py) must leave exactly the
    # first submission's verdict row, not two. is_claimed (target "matched",
    # outside VERDICT_ALLOWED_STATUSES) rather than ignore/is_other: those
    # target quarantine/inconclusive, which are self-loop-valid transitions
    # (needed so is_other/ignore work starting from either allowed status),
    # so a second identical submission would legitimately succeed again
    # rather than 409 — not the scenario under test here.
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")

    with TestClient(app) as client:
        first = client.post(f"{API_PREFIX}/jobs/{job_id}/verdict", json={"verdict": "is_claimed"})
        second = client.post(f"{API_PREFIX}/jobs/{job_id}/verdict", json={"verdict": "is_claimed"})

    assert first.status_code == 200
    assert second.status_code == 409
    with session_factory() as session:
        verdicts = session.execute(select(Verdict).where(Verdict.job_id == job_id)).scalars().all()
        assert len(verdicts) == 1


# -- approve / reject -----------------------------------------------------


class FakeRemediator:
    calls: ClassVar[list[tuple]] = []

    def __init__(
        self, client, cfg, session_factory, maparr, dry_run: bool = False, trash_cfg=None
    ) -> None:
        self.session_factory = session_factory

    async def replace(self, job, worker_id) -> None:
        FakeRemediator.calls.append(("replace", job.id, worker_id))
        with self.session_factory() as session:
            db_job = session.get(Job, job.id)
            jobs.release(session, db_job, "remediated", worker_id)

    async def remap(self, job, target_ids, worker_id) -> None:
        # The targets are recorded, not discarded: a remap that reaches the
        # remediator with an empty set is exactly the bug this stands in for.
        FakeRemediator.calls.append(("remap", job.id, worker_id, sorted(target_ids)))
        with self.session_factory() as session:
            db_job = session.get(Job, job.id)
            jobs.release(session, db_job, "remediated", worker_id)


def test_approve_quarantine_with_proposed_replace_invokes_remediator(app, monkeypatch):
    FakeRemediator.calls = []
    monkeypatch.setattr("impostarr.api.routes.Remediator", FakeRemediator)
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")
    _make_verdict(session_factory, job_id, proposed_action={"kind": "replace"})

    with TestClient(app) as client:
        response = client.post(f"{API_PREFIX}/jobs/{job_id}/approve")

    assert response.status_code == 200
    assert response.json() == {"result": "remediated"}
    assert FakeRemediator.calls == [("replace", job_id, "api-anon")]
    assert _get_job(session_factory, job_id).status == "remediated"


def test_approve_human_verdict_remaps_to_the_idents_maparr_ids(app, monkeypatch):
    FakeRemediator.calls = []
    monkeypatch.setattr("impostarr.api.routes.Remediator", FakeRemediator)
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")
    _make_verdict(session_factory, job_id, source="human", human_ident={"episode_ids": [9102]})

    with TestClient(app) as client:
        response = client.post(f"{API_PREFIX}/jobs/{job_id}/approve")

    assert response.status_code == 200
    # the ident's own maparr ids reach the remediator, not an empty set.
    assert FakeRemediator.calls == [("remap", job_id, "api-anon", [9102])]


def test_approve_legacy_human_ident_409s_rather_than_guessing(app):
    """A verdict row written before contract v2 carries (season, episodes).
    Nothing can convert it — the conversion needs maparr, which a migration
    has no access to — so approving it is refused, not guessed at."""
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")
    _make_verdict(
        session_factory, job_id, source="human",
        human_ident={"season": 1, "episodes": [2], "source": "tvdb"},
    )

    with TestClient(app) as client:
        response = client.post(f"{API_PREFIX}/jobs/{job_id}/approve")

    assert response.status_code == 409
    assert response.json()["detail"] == "verdict predates maparr ids; re-submit the verdict"
    assert _get_job(session_factory, job_id).status == "quarantine"


def test_approve_pre_v2_remap_proposal_409s_rather_than_misreading_sonarr_ids(app):
    """A verdict with no `claimed_episode_ids` predates maparr ids, so its
    remap targets are Sonarr ids; approving would hand them over as maparr ids."""
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")
    _make_verdict(
        session_factory, job_id,
        proposed_action={"kind": "remap", "target_episode_ids": [9102]},
    )

    with TestClient(app) as client:
        response = client.post(f"{API_PREFIX}/jobs/{job_id}/approve")

    assert response.status_code == 409
    assert response.json()["detail"] == "verdict predates maparr ids; requeue the job"
    assert _get_job(session_factory, job_id).status == "quarantine"


def test_approve_wrong_state_409(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="pending")

    with TestClient(app) as client:
        response = client.post(f"{API_PREFIX}/jobs/{job_id}/approve")

    assert response.status_code == 409


def test_replace_quarantine_with_no_proposed_action_invokes_remediator(app, monkeypatch):
    FakeRemediator.calls = []
    monkeypatch.setattr("impostarr.api.routes.Remediator", FakeRemediator)
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")
    # No verdict at all -- replace must not require one.

    with TestClient(app) as client:
        response = client.post(f"{API_PREFIX}/jobs/{job_id}/replace")

    assert response.status_code == 200
    assert response.json() == {"result": "remediated"}
    assert FakeRemediator.calls == [("replace", job_id, "api-anon")]
    assert _get_job(session_factory, job_id).status == "remediated"


def test_replace_inconclusive_invokes_remediator(app, monkeypatch):
    FakeRemediator.calls = []
    monkeypatch.setattr("impostarr.api.routes.Remediator", FakeRemediator)
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="inconclusive")
    _make_verdict(session_factory, job_id, outcome="inconclusive", proposed_action={"kind": "remap", "target_episode_ids": [1]})

    with TestClient(app) as client:
        response = client.post(f"{API_PREFIX}/jobs/{job_id}/replace")

    assert response.status_code == 200
    assert response.json() == {"result": "remediated"}
    assert FakeRemediator.calls == [("replace", job_id, "api-anon")]


def test_replace_wrong_state_409(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="pending")

    with TestClient(app) as client:
        response = client.post(f"{API_PREFIX}/jobs/{job_id}/replace")

    assert response.status_code == 409


def test_replace_matched_state_409(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="matched")

    with TestClient(app) as client:
        response = client.post(f"{API_PREFIX}/jobs/{job_id}/replace")

    assert response.status_code == 409


def test_reject_clears_proposed_action(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="quarantine")
    verdict_id = _make_verdict(session_factory, job_id, proposed_action={"kind": "replace"})

    with TestClient(app) as client:
        response = client.post(f"{API_PREFIX}/jobs/{job_id}/reject")

    assert response.status_code == 200
    assert response.json() == {"result": "quarantine"}
    with session_factory() as session:
        assert session.get(Verdict, verdict_id).proposed_action is None
    assert _get_job(session_factory, job_id).status == "quarantine"


# -- park / unpark / rerun --------------------------------------------------


def test_park_unpark_happy_path(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="pending")

    with TestClient(app) as client:
        park_response = client.post(f"{API_PREFIX}/jobs/{job_id}/park")
        assert park_response.json() == {"result": "hold"}
        unpark_response = client.post(f"{API_PREFIX}/jobs/{job_id}/unpark")
        assert unpark_response.json() == {"result": "pending"}


def test_park_on_active_job_409(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="pending")
    with session_factory() as session:
        claim_next(session, "worker-1")

    with TestClient(app) as client:
        response = client.post(f"{API_PREFIX}/jobs/{job_id}/park")

    assert response.status_code == 409


def test_rerun_from_error_to_pending(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="error", attempts=3)

    with TestClient(app) as client:
        response = client.post(f"{API_PREFIX}/jobs/{job_id}/rerun")

    assert response.status_code == 200
    assert response.json() == {"result": "pending"}
    reloaded = _get_job(session_factory, job_id)
    assert reloaded.status == "pending"
    assert reloaded.attempts == 0


def test_rerun_on_pending_job_409(app):
    session_factory = _session_factory(app)
    instance_id = _make_instance(session_factory)
    file_id = _make_file(session_factory, instance_id)
    job_id = _make_job(session_factory, file_id, status="pending")

    with TestClient(app) as client:
        response = client.post(f"{API_PREFIX}/jobs/{job_id}/rerun")

    assert response.status_code == 409


# -- backfill -----------------------------------------------------------


def test_backfill_invokes_discoverer(app, monkeypatch):
    runtime = app.state.instances["main"]
    backfill_mock = AsyncMock(return_value=DiscoveryResult(created=7, skipped=2))
    monkeypatch.setattr(runtime.discoverer, "backfill_step", backfill_mock)

    with TestClient(app) as client:
        response = client.post(f"{API_PREFIX}/instances/main/backfill", json={"batch_size": 10})

    assert response.status_code == 200
    assert response.json() == {"created": 7, "skipped": 2}
    backfill_mock.assert_awaited_once_with(10, reset=False, series_id=None)


def test_backfill_passes_reset_and_series_id_through(app, monkeypatch):
    runtime = app.state.instances["main"]
    backfill_mock = AsyncMock(return_value=DiscoveryResult(created=0, skipped=0))
    monkeypatch.setattr(runtime.discoverer, "backfill_step", backfill_mock)

    with TestClient(app) as client:
        response = client.post(
            f"{API_PREFIX}/instances/main/backfill",
            json={"batch_size": 10, "reset": True, "series_id": 42},
        )

    assert response.status_code == 200
    backfill_mock.assert_awaited_once_with(10, reset=True, series_id=42)


def test_backfill_unknown_instance_404(app):
    with TestClient(app) as client:
        response = client.post(f"{API_PREFIX}/instances/nope/backfill", json={"batch_size": 10})
    assert response.status_code == 404


# -- SSE ------------------------------------------------------------------
#
# httpx's ASGITransport (this version) fully drains an ASGI app's response
# before returning anything — incompatible with an infinite SSE generator.
# Starlette's TestClient streams for real, but runs the ASGI app on a
# separate portal thread, and `EventBus.publish()` (asyncio.Queue.put_nowait
# under the hood) isn't safe to call cross-thread — a publish from the test's
# own thread just doesn't reliably wake the subscriber's `queue.get()`. Both
# gaps are test-harness artifacts, not a production concern (the worker pool
# publishes from the same event loop the app runs on, under uvicorn). So:
# a real HTTP-level smoke test for wiring/content-type, plus same-event-loop
# tests of `_event_stream` (the exact function `GET /events` calls) for the
# publish -> job_update behavior and the periodic stats/heartbeat behavior.


def test_sse_events_http_smoke(app, monkeypatch):
    # Starlette's StreamingResponse doesn't hand back headers until the
    # first chunk is ready, so a real client blocks for STATS_INTERVAL_S
    # (15s) if nothing is published first — shrink it so this HTTP-level
    # wiring check (route mounted, correct content-type) stays fast.
    monkeypatch.setattr("impostarr.api.routes.STATS_INTERVAL_S", 0.01)
    with TestClient(app) as client, client.stream("GET", f"{API_PREFIX}/events") as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")


class _FakeAppState:
    def __init__(self, app):
        self.event_bus = app.state.event_bus
        self.session_factory = app.state.session_factory


class _FakeRequest:
    """Just enough of `Request` for `_event_stream`, which only reads
    `request.app.state.{event_bus,session_factory}`."""

    def __init__(self, app):
        self.app = type("App", (), {"state": _FakeAppState(app)})()


@pytest.mark.asyncio
async def test_sse_event_stream_yields_published_job_update(app):
    from impostarr.api.routes import _event_stream

    stream = _event_stream(_FakeRequest(app))

    async def publish_soon():
        await asyncio.sleep(0.05)
        app.state.event_bus.publish({"type": "job_update", "job_id": 123, "status": "matched"})

    publisher = asyncio.create_task(publish_soon())

    async def read_job_update() -> dict:
        async for chunk in stream:
            if chunk.startswith("event: job_update"):
                data_line = chunk.splitlines()[1]
                return json.loads(data_line.removeprefix("data:").strip())
        raise AssertionError("stream ended before a job_update event arrived")

    try:
        event = await asyncio.wait_for(read_job_update(), timeout=5)
    finally:
        await publisher
        await stream.aclose()

    assert event == {"type": "job_update", "job_id": 123, "status": "matched"}


@pytest.mark.asyncio
async def test_sse_event_stream_periodic_stats_and_heartbeat(app, monkeypatch):
    monkeypatch.setattr("impostarr.api.routes.STATS_INTERVAL_S", 0.05)
    from impostarr.api.routes import _event_stream

    stream = _event_stream(_FakeRequest(app))
    try:
        stats_chunk = await asyncio.wait_for(stream.__anext__(), timeout=5)
        heartbeat_chunk = await asyncio.wait_for(stream.__anext__(), timeout=5)
    finally:
        await stream.aclose()

    assert stats_chunk.startswith("event: stats")
    stats = json.loads(stats_chunk.splitlines()[1].removeprefix("data:").strip())
    assert set(stats) == {
        "hold", "pending", "active", "matched", "quarantine", "inconclusive", "error", "remediated",
    }
    assert heartbeat_chunk == ": heartbeat\n\n"


# -- trash --------------------------------------------------------------


@respx.mock
def test_list_trash_returns_active_items_newest_first(app, tmp_path):
    # maparr knows Sonarr series 1 and its episode 101 only; the series-2
    # row exercises the graceful-fallback path (item 17): a row maparr
    # can't name degrades to its raw-id label rather than 500ing the whole
    # trash listing.
    app.state.maparr = stub_maparr(series_id=1)
    app.state.maparr.show_doc["title"] = "Series One"
    session_factory = _session_factory(app)
    older_id = _make_trash_item(
        session_factory, tmp_path, trash_path=tmp_path / "trash/main/a-1", series_id=1,
    )
    newer_id = _make_trash_item(
        session_factory, tmp_path, trash_path=tmp_path / "trash/main/b-2",
        series_id=2, episode_ids=[999],
    )
    with session_factory() as session:
        older = session.get(TrashItem, older_id)
        older.trashed_at = datetime.now(UTC) - timedelta(hours=1)
        session.commit()

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/trash")

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    assert [item["id"] for item in body["items"]] == [newer_id, older_id]
    first = body["items"][0]
    assert set(first) == {
        "id", "instance", "original_path", "trash_path", "series_id", "series_title",
        "episode_ids", "episode_label", "episode_tvdb_ids", "size", "trashed_at",
        "expires_at", "expires_in_s",
    }
    assert first["instance"] == "main"
    assert first["expires_in_s"] > 0
    # newest item (series_id=2, episode 999) is unknown to maparr -> fallback.
    assert first["series_title"] is None
    assert first["episode_label"] == "episode 999"
    assert first["episode_tvdb_ids"] is None
    # oldest item (series_id=1) resolves fully.
    older_item = body["items"][1]
    assert older_item["series_title"] == "Series One"
    assert older_item["episode_label"] == "S01E01"
    assert older_item["episode_tvdb_ids"] == [509101]
    # the trash row's own ids stay Sonarr's.
    assert older_item["episode_ids"] == [101]


@respx.mock
def test_list_trash_excludes_already_deleted_items(app, tmp_path):
    session_factory = _session_factory(app)
    active_id = _make_trash_item(session_factory, tmp_path)
    deleted_id = _make_trash_item(
        session_factory, tmp_path, trash_path=tmp_path / "trash/main/x-2",
    )
    with session_factory() as session:
        item = session.get(TrashItem, deleted_id)
        item.deleted_at = datetime.now(UTC)
        item.outcome = "deleted"
        session.commit()

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/trash")

    ids = [item["id"] for item in response.json()["items"]]
    assert ids == [active_id]


@respx.mock
def test_list_trash_resolves_multi_episode_label(app, tmp_path):
    session_factory = _session_factory(app)
    _make_trash_item(session_factory, tmp_path, episode_ids=[101, 102])

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/trash")

    item = response.json()["items"][0]
    assert item["episode_label"] == "S01E01-E02"


def test_list_trash_one_maparr_lookup_per_distinct_series(app, tmp_path):
    calls: list[tuple] = []
    stub = stub_maparr()
    stub.find_shows = _counting(stub.find_shows, calls, "show")
    stub.find_episodes = _counting(stub.find_episodes, calls, "episode")
    app.state.maparr = stub
    session_factory = _session_factory(app)
    _make_trash_item(session_factory, tmp_path, trash_path=tmp_path / "trash/main/a-1")
    _make_trash_item(session_factory, tmp_path, trash_path=tmp_path / "trash/main/b-2")
    _make_trash_item(session_factory, tmp_path, trash_path=tmp_path / "trash/main/c-3")

    with TestClient(app) as client:
        response = client.get(f"{API_PREFIX}/trash")

    assert response.status_code == 200
    assert len(response.json()["items"]) == 3
    # 3 rows, all series_id=42 / episode 101 -> one lookup of each.
    assert calls == [("show",), ("episode",)]


def test_delete_trash_item_unlinks_and_marks_deleted(app, tmp_path):
    session_factory = _session_factory(app)
    item_id = _make_trash_item(session_factory, tmp_path)
    trash_path = _get_trash_item(session_factory, item_id).trash_path

    with TestClient(app) as client:
        response = client.delete(f"{API_PREFIX}/trash/{item_id}")

    assert response.status_code == 200
    assert response.json() == {"result": "deleted"}
    assert not os.path.exists(trash_path)
    item = _get_trash_item(session_factory, item_id)
    assert item.outcome == "deleted"
    assert item.deleted_at is not None


def test_delete_trash_item_404_when_missing(app):
    with TestClient(app) as client:
        response = client.delete(f"{API_PREFIX}/trash/999999")
    assert response.status_code == 404


def test_delete_trash_item_409_when_already_deleted(app, tmp_path):
    session_factory = _session_factory(app)
    item_id = _make_trash_item(session_factory, tmp_path)
    with session_factory() as session:
        item = session.get(TrashItem, item_id)
        item.deleted_at = datetime.now(UTC)
        item.outcome = "deleted"
        session.commit()

    with TestClient(app) as client:
        response = client.delete(f"{API_PREFIX}/trash/{item_id}")

    assert response.status_code == 409


def test_restore_trash_item_copies_file_back_and_marks_restored(app, tmp_path):
    session_factory = _session_factory(app)
    original_path = tmp_path / "media" / "Show" / "S01E01.mkv"
    item_id = _make_trash_item(session_factory, tmp_path, original_path=original_path)

    with TestClient(app) as client:
        response = client.post(f"{API_PREFIX}/trash/{item_id}/restore")

    assert response.status_code == 200
    body = response.json()
    assert body["result"] == "restored"
    assert body["original_path"] == str(original_path)
    assert "not re-imported into Sonarr" in body["note"]
    assert original_path.exists()
    item = _get_trash_item(session_factory, item_id)
    assert item.outcome == "restored"
    assert item.deleted_at is not None


def test_restore_trash_item_409_when_original_path_occupied(app, tmp_path):
    session_factory = _session_factory(app)
    original_path = tmp_path / "media" / "Show" / "S01E01.mkv"
    original_path.parent.mkdir(parents=True, exist_ok=True)
    original_path.write_bytes(b"already there")
    item_id = _make_trash_item(session_factory, tmp_path, original_path=original_path)

    with TestClient(app) as client:
        response = client.post(f"{API_PREFIX}/trash/{item_id}/restore")

    assert response.status_code == 409
    item = _get_trash_item(session_factory, item_id)
    assert item.outcome is None  # restore never partially applied
