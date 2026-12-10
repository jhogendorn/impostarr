"""Tests for `impostarr.evaluate.cli`: config forcing, preflight, argument
parsing, and the per-file orchestration loop.

Orchestration tests mock at the `bootstrap.build_engine` boundary (a fake
`EngineParts`-shaped object) and stub `runner.run_file` (the DB/pipeline
mechanics are `test_runner.py`'s job) and `cli.SonarrClient` (a fake
client, mirroring `test_claims.py`'s `FakeSonarrClient`) -- but exercise
the REAL `claims.resolve_file`/`answers.resolve_expectation` against that
fake client, so claim resolution and expectation resolution are genuinely
integrated through `cli.main`, not mocked away.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import yaml

from impostarr.dag.document import CourtDocument, CourtNode
from impostarr.evaluate import cli
from impostarr.evaluate.runner import RunOutcome
from impostarr.maparr import MaparrUnavailable
from impostarr.models import Verdict
from impostarr.plugins.loader import load_plugins
from impostarr.sonarr.types import Episode, EpisodeFile, Series
from tests.plugins.conftest import StubMaparr, maparr_episode, maparr_show

# -- shared fixtures / helpers -----------------------------------------------


def _base_config(tmp_path: Path, **overrides) -> dict:
    cfg: dict = {
        "state_dir": str(tmp_path / "state"),
        "sonarr": [
            {
                "name": "main",
                "url": "http://sonarr.test:8989",
                "api_key": "test-key",
                "staging_dir": str(tmp_path / "staging"),
                "path_mappings": [{"sonarr": "/tv", "local": str(tmp_path / "tv")}],
            }
        ],
        "workers": {"transcriber": "none"},
    }
    cfg.update(overrides)
    return cfg


def _write_config(tmp_path: Path, **overrides) -> Path:
    path = tmp_path / "config.yml"
    path.write_text(yaml.dump(_base_config(tmp_path, **overrides)))
    return path


def _court_doc(plugin: str, config: dict, *, name: str = "test-court") -> CourtDocument:
    root = CourtNode(node_path="court[0]", kind="expert", plugin=plugin, config=config)
    return CourtDocument(name=name, root=root)


# -- load_eval_settings -------------------------------------------------


def test_load_eval_settings_forces_dry_run_and_approval_required(tmp_path):
    path = _write_config(tmp_path, dry_run=False, approval_required=False)

    settings = cli.load_eval_settings(path)

    assert settings.dry_run is True
    assert settings.approval_required is True


def test_load_eval_settings_refuses_db_dsn(tmp_path):
    path = _write_config(tmp_path, db={"dsn": "postgresql://x/y"})

    with pytest.raises(SystemExit, match="db.dsn"):
        cli.load_eval_settings(path)


def test_load_eval_settings_refuses_extensions_sources(tmp_path):
    path = _write_config(tmp_path, extensions={"sources": ["some-package"]})

    with pytest.raises(SystemExit, match="extensions.sources"):
        cli.load_eval_settings(path)


def test_load_eval_settings_refuses_zero_sonarr_instances(tmp_path):
    path = _write_config(tmp_path, sonarr=[])

    with pytest.raises(SystemExit, match="one sonarr instance"):
        cli.load_eval_settings(path)


def test_load_eval_settings_refuses_multiple_sonarr_instances(tmp_path):
    cfg = _base_config(tmp_path)
    second = dict(cfg["sonarr"][0])
    second["name"] = "second"
    cfg["sonarr"].append(second)
    path = tmp_path / "config.yml"
    path.write_text(yaml.dump(cfg))

    with pytest.raises(SystemExit, match="one sonarr instance"):
        cli.load_eval_settings(path)


def test_load_eval_settings_defaults_assets_dir_under_state_dir(tmp_path):
    path = _write_config(tmp_path)

    settings = cli.load_eval_settings(path)

    assert settings.assets_dir == settings.state_dir / "assets"


def test_load_eval_settings_keeps_explicit_assets_dir(tmp_path):
    custom = tmp_path / "custom-assets"
    path = _write_config(tmp_path, assets_dir=str(custom))

    settings = cli.load_eval_settings(path)

    assert settings.assets_dir == custom


# -- preflight ------------------------------------------------------------


async def test_preflight_reports_missing_ffmpeg_and_ffprobe(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    settings = cli.load_eval_settings(_write_config(tmp_path))
    court_doc = _court_doc("whisper-subs", {})

    missing = await cli.preflight(settings, court_doc, _stub_maparr())

    assert "ffmpeg" in missing
    assert "ffprobe" in missing


async def test_preflight_reports_unreachable_maparr(tmp_path, monkeypatch):
    class DownMaparr:
        async def health(self):
            raise MaparrUnavailable("connection refused")

    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    settings = cli.load_eval_settings(_write_config(tmp_path))

    missing = await cli.preflight(settings, _court_doc("whisper-subs", {}), DownMaparr())

    assert len(missing) == 1
    assert "maparr" in missing[0]
    assert "connection refused" in missing[0]


async def test_preflight_clean_when_tools_and_transcriber_and_no_llm_expert(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    settings = cli.load_eval_settings(_write_config(tmp_path))
    court_doc = _court_doc("whisper-subs", {})

    missing = await cli.preflight(settings, court_doc, _stub_maparr())

    assert missing == []


async def test_preflight_reports_unresolvable_transcriber(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    settings = cli.load_eval_settings(
        _write_config(tmp_path, workers={"transcriber": "no-such-backend"})
    )
    court_doc = _court_doc("whisper-subs", {})

    missing = await cli.preflight(settings, court_doc, _stub_maparr())

    assert len(missing) == 1
    assert "no-such-backend" in missing[0]


async def test_preflight_reports_missing_llm_key(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    settings = cli.load_eval_settings(_write_config(tmp_path))
    court_doc = _court_doc("subs-llm", {})

    missing = await cli.preflight(settings, court_doc, _stub_maparr())

    assert len(missing) == 1
    assert "subs-llm" in missing[0]


async def test_preflight_llm_key_satisfied_by_api_key(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    settings = cli.load_eval_settings(_write_config(tmp_path))
    court_doc = _court_doc("transcript-llm", {"api_key": "sk-real"})

    missing = await cli.preflight(settings, court_doc, _stub_maparr())

    assert missing == []


async def test_preflight_llm_key_satisfied_by_providers_list(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    settings = cli.load_eval_settings(_write_config(tmp_path))
    court_doc = _court_doc(
        "subs-llm",
        {"providers": [{"name": "local", "base_url": "http://x", "model": "m", "api_key": "k"}]},
    )

    missing = await cli.preflight(settings, court_doc, _stub_maparr())

    assert missing == []


async def test_preflight_llm_key_satisfied_by_custom_base_url_without_key(tmp_path, monkeypatch):
    # A local, keyless endpoint (e.g. Ollama) is "configured" per the
    # plugins' own check even with no api_key, as long as base_url was
    # changed from the shared default.
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    settings = cli.load_eval_settings(_write_config(tmp_path))
    court_doc = _court_doc("subs-llm", {"base_url": "http://localhost:11434/v1"})

    missing = await cli.preflight(settings, court_doc, _stub_maparr())

    assert missing == []


# -- LLM preflight drift guard ---------------------------------------------
#
# `cli._missing_llm_keys` hardcodes both the expert names and the shared
# default base URL because `preflight` has no plugin registry to look
# either up from (see cli.py's "LLM key check" docstring). These two tests
# pin that duplication against the real plugins so a change on either side
# fails loudly here instead of preflight silently going stale.


def test_llm_default_base_url_matches_both_plugins():
    from impostarr_expert_subs_llm.plugin import DEFAULT_BASE_URL as SUBS_LLM_DEFAULT_BASE_URL
    from impostarr_expert_transcript_llm.plugin import (
        DEFAULT_BASE_URL as TRANSCRIPT_LLM_DEFAULT_BASE_URL,
    )

    assert cli._LLM_DEFAULT_BASE_URL == SUBS_LLM_DEFAULT_BASE_URL
    assert cli._LLM_DEFAULT_BASE_URL == TRANSCRIPT_LLM_DEFAULT_BASE_URL


def test_llm_provider_experts_covers_every_registry_expert_with_providers_field():
    for loaded in load_plugins():
        config_model = type(loaded.plugin).config_model
        if config_model is not None and "providers" in config_model.model_fields:
            assert loaded.plugin.name in cli._LLM_PROVIDER_EXPERTS


# -- argument parsing -------------------------------------------------------


def test_parse_args_expect_without_file_errors():
    with pytest.raises(SystemExit):
        cli.parse_args(["--expect", "tvdb:S01E01", "--config", "x.yml"])


def test_parse_args_file_without_expect_errors():
    with pytest.raises(SystemExit):
        cli.parse_args(["episode.mkv", "--config", "x.yml"])


def test_parse_args_answers_and_file_mutually_exclusive():
    with pytest.raises(SystemExit):
        cli.parse_args(
            ["episode.mkv", "--expect", "tvdb:S01E01", "--answers", "a.yml", "--config", "x.yml"]
        )


def test_parse_args_compare_without_config_errors():
    with pytest.raises(SystemExit):
        cli.parse_args(["--compare"])


def test_parse_args_requires_one_form():
    with pytest.raises(SystemExit):
        cli.parse_args(["--config", "x.yml"])


def test_parse_args_single_file_happy_path():
    args = cli.parse_args(["episode.mkv", "--expect", "tvdb:S01E01", "--config", "x.yml"])

    assert args.file == Path("episode.mkv")
    assert args.expect == "tvdb:S01E01"
    assert args.answers is None
    assert args.compare is None


def test_parse_args_batch_happy_path():
    args = cli.parse_args(["--answers", "a.yml", "--config", "x.yml"])

    assert args.answers == Path("a.yml")
    assert args.file is None


def test_parse_args_compare_defaults_n():
    args = cli.parse_args(["--compare", "--config", "x.yml"])

    assert args.compare == cli.DEFAULT_COMPARE_N


def test_parse_args_compare_explicit_n():
    args = cli.parse_args(["--compare", "3", "--config", "x.yml"])

    assert args.compare == 3


# -- orchestration ----------------------------------------------------------


class FakeSonarrClient:
    def __init__(self, series, episode_files, episodes):
        self._series = series
        self._episode_files = episode_files
        self._episodes = episodes
        self.closed = False

    async def all_series(self):
        return self._series

    async def episode_files(self, series_id):
        return self._episode_files.get(series_id, [])

    async def episodes(self, series_id):
        return self._episodes.get(series_id, [])

    async def close(self):
        self.closed = True


# maparr's ids for the fake Sonarr's show and episodes. They differ from
# Sonarr's (series 42, episodes 555/556) on purpose: a PASS needs the
# expectation and the claim both in maparr's id space.
MAPARR_SHOW_ID = 7
MAPARR_EPISODE_IDS = {555: 777, 556: 778}


def _stub_maparr() -> StubMaparr:
    return StubMaparr(
        maparr_show(id=MAPARR_SHOW_ID, alt={"sonarr": {"main": {"id": 42, "join": "spine"}}}),
        [
            maparr_episode(777, 1, 1, sonarr_id=555, show=MAPARR_SHOW_ID),
            maparr_episode(778, 1, 2, sonarr_id=556, show=MAPARR_SHOW_ID),
        ],
    )


def _maparr_claim(resolved) -> frozenset[int]:
    """What `process_job` stores as `verdicts.claimed_episode_ids`."""
    return frozenset(MAPARR_EPISODE_IDS[i] for i in resolved.episode_ids)


class FakeEngineParts:
    def __init__(self, court_doc):
        self.court_doc = court_doc
        self.refsubs_http_client = httpx.AsyncClient()
        self.maparr_http_client = httpx.AsyncClient()
        self.maparr = _stub_maparr()
        self.make_deps_calls: list[tuple] = []

    def make_deps(self, instance_cfg, worker_id, sonarr_client, event_bus=None):
        self.make_deps_calls.append((instance_cfg, worker_id, sonarr_client))
        return object()  # opaque -- runner.run_file is stubbed in these tests


def _series(id_=42, path="/tv/Show"):
    return Series.model_validate(
        {
            "id": id_, "title": "Show", "tvdbId": 1, "imdbId": None, "tmdbId": None,
            "titleSlug": "show", "path": path,
        }
    )


def _episode_file(id_, series_id, path):
    return EpisodeFile.model_validate({"id": id_, "seriesId": series_id, "path": path, "size": 1})


def _episode(id_, episode_file_id, *, season=1, number=1):
    return Episode.model_validate(
        {
            "id": id_, "seasonNumber": season, "episodeNumber": number,
            "episodeFileId": episode_file_id, "hasFile": True,
        }
    )


def _install_fake_engine(monkeypatch, court_doc, build_calls: list) -> list[FakeEngineParts]:
    """Returns `parts_holder`: the `FakeEngineParts` instance(s)
    `fake_build_engine` produced, so a test can inspect e.g.
    `make_deps_calls` or `refsubs_http_client.is_closed` after `cli.main`
    returns."""
    parts_holder: list[FakeEngineParts] = []

    def fake_build_engine(settings, *, install_extensions, court_path=None):
        parts = FakeEngineParts(court_doc)
        build_calls.append(
            {"settings": settings, "install_extensions": install_extensions, "court_path": court_path}
        )
        parts_holder.append(parts)
        return parts

    monkeypatch.setattr("impostarr.bootstrap.build_engine", fake_build_engine)
    return parts_holder


def _install_no_missing_tools(monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")


def _install_fake_sonarr_client(monkeypatch, fake_client):
    def factory(url, api_key, *, dry_run=False):
        return fake_client

    monkeypatch.setattr(cli, "SonarrClient", factory)


def _install_fixed_git_describe(monkeypatch, value="v0-test"):
    monkeypatch.setattr(cli, "_git_describe", lambda: value)


async def test_main_compare_form_prints_without_building_engine(tmp_path, monkeypatch, capsys):
    build_calls: list = []
    monkeypatch.setattr(
        "impostarr.bootstrap.build_engine",
        lambda *a, **k: build_calls.append(1) or FakeEngineParts(_court_doc("whisper-subs", {})),
    )
    settings_path = _write_config(tmp_path)
    from impostarr.evaluate import scorecard as scorecard_mod

    log_path = tmp_path / "state" / "runs.jsonl"
    scorecard_mod.append_run_log(log_path, "prior run", "v1", "default", [], [])

    exit_code = await cli.main(["--compare", "1", "--config", str(settings_path)])

    assert exit_code == 0
    assert build_calls == []
    out = capsys.readouterr().out
    assert "prior run" in out


async def test_main_single_file_pass(tmp_path, monkeypatch, capsys):
    court_doc = _court_doc("whisper-subs", {})
    build_calls: list = []
    parts_holder = _install_fake_engine(monkeypatch, court_doc, build_calls)
    _install_no_missing_tools(monkeypatch)
    _install_fixed_git_describe(monkeypatch)

    series = _series()
    ep_file = _episode_file(9001, 42, "/tv/Show/S01E01.mkv")
    episode = _episode(555, 9001)
    fake_client = FakeSonarrClient([series], {42: [ep_file]}, {42: [episode]})
    _install_fake_sonarr_client(monkeypatch, fake_client)

    async def fake_run_file(deps, resolved, local_path):
        return RunOutcome(
            job_id=1, status="matched",
            verdict=Verdict(job_id=1, outcome="matched", source="auto", s_claimed=0.9, s_alt=0.1),
            ruling=None, claimed_ids=_maparr_claim(resolved),
        )

    monkeypatch.setattr("impostarr.evaluate.runner.run_file", fake_run_file)

    media_path = tmp_path / "tv" / "Show" / "S01E01.mkv"
    settings_path = _write_config(tmp_path)

    exit_code = await cli.main(
        [str(media_path), "--expect", "tvdb:S01E01", "--config", str(settings_path)]
    )

    assert exit_code == 0
    out = capsys.readouterr().out
    assert "PASS" in out
    assert not (tmp_path / "state" / "runs.jsonl").exists()
    assert fake_client.closed is True
    assert build_calls[0]["install_extensions"] is False
    assert build_calls[0]["court_path"] is None

    [(make_deps_instance_cfg, make_deps_worker_id, make_deps_client)] = (
        parts_holder[0].make_deps_calls
    )
    assert make_deps_worker_id == "evaluate"
    assert make_deps_client is fake_client
    assert make_deps_instance_cfg.name == "main"


async def _run_single(tmp_path, monkeypatch, expect, *, maparr=None):
    court_doc = _court_doc("whisper-subs", {})
    parts_holder = _install_fake_engine(monkeypatch, court_doc, [])
    _install_no_missing_tools(monkeypatch)
    _install_fixed_git_describe(monkeypatch)
    fake_client = FakeSonarrClient(
        [_series()],
        {42: [_episode_file(9001, 42, "/tv/Show/S01E01.mkv")]},
        {42: [_episode(555, 9001)]},
    )
    _install_fake_sonarr_client(monkeypatch, fake_client)

    async def fake_run_file(deps, resolved, local_path):
        return RunOutcome(
            job_id=1, status="matched",
            verdict=Verdict(job_id=1, outcome="matched", source="auto", s_claimed=0.9, s_alt=0.1),
            ruling=None, claimed_ids=_maparr_claim(resolved),
        )

    monkeypatch.setattr("impostarr.evaluate.runner.run_file", fake_run_file)
    media_path = tmp_path / "tv" / "Show" / "S01E01.mkv"
    settings_path = _write_config(tmp_path)

    original_make = FakeEngineParts.__init__

    def init_with_maparr(self, court_doc):
        original_make(self, court_doc)
        if maparr is not None:
            self.maparr = maparr

    monkeypatch.setattr(FakeEngineParts, "__init__", init_with_maparr)
    await cli.main([str(media_path), "--expect", expect, "--config", str(settings_path)])
    return parts_holder


@pytest.mark.parametrize(
    ("expect", "verdict_word"),
    [
        ("tvdb:S01E01", "PASS"),
        ("maparr:777", "PASS"),
        # Sonarr's own id for the episode: the wrong id space.
        ("maparr:555", "FAIL"),
        ("tvdb:S01E02", "FAIL"),
    ],
)
async def test_main_scores_in_maparr_ids(tmp_path, monkeypatch, capsys, expect, verdict_word):
    await _run_single(tmp_path, monkeypatch, expect)

    out = capsys.readouterr().out
    assert verdict_word in out
    assert ("PASS" in out) == (verdict_word == "PASS")


async def test_main_unresolvable_number_is_a_per_file_error(tmp_path, monkeypatch, capsys):
    await _run_single(tmp_path, monkeypatch, "tvdb:S09E09")

    captured = capsys.readouterr()
    assert "does not resolve" in captured.err
    assert "FAIL" in captured.out


async def test_main_show_unknown_to_maparr_is_a_per_file_error(tmp_path, monkeypatch, capsys):
    empty = StubMaparr(maparr_show(id=99, alt={}), [])

    await _run_single(tmp_path, monkeypatch, "tvdb:S01E01", maparr=empty)

    assert "maparr has no show for Sonarr series 42" in capsys.readouterr().err


async def test_main_batch_continues_past_per_file_claim_error(tmp_path, monkeypatch, capsys):
    court_doc = _court_doc("whisper-subs", {})
    build_calls: list = []
    parts_holder = _install_fake_engine(monkeypatch, court_doc, build_calls)
    _install_no_missing_tools(monkeypatch)
    _install_fixed_git_describe(monkeypatch)

    series = _series()
    ep_file = _episode_file(9001, 42, "/tv/Show/S01E01.mkv")
    episode = _episode(555, 9001)
    # Only ep1 is known to Sonarr -- ep2's path resolves nowhere, so
    # claims.resolve_file raises ClaimError for real on that row.
    fake_client = FakeSonarrClient([series], {42: [ep_file]}, {42: [episode]})
    _install_fake_sonarr_client(monkeypatch, fake_client)

    async def fake_run_file(deps, resolved, local_path):
        return RunOutcome(
            job_id=1, status="matched",
            verdict=Verdict(job_id=1, outcome="matched", source="auto", s_claimed=0.9, s_alt=0.1),
            ruling=None, claimed_ids=_maparr_claim(resolved),
        )

    monkeypatch.setattr("impostarr.evaluate.runner.run_file", fake_run_file)

    (tmp_path / "tv" / "Show").mkdir(parents=True)
    answers_path = tmp_path / "answers.yml"
    answers_path.write_text(
        yaml.dump(
            {
                "files": [
                    {"path": str(tmp_path / "tv" / "Show" / "S01E01.mkv"), "expect": "tvdb:S01E01"},
                    {"path": str(tmp_path / "tv" / "Show" / "S01E02.mkv"), "expect": "tvdb:S01E02"},
                ]
            }
        )
    )
    settings_path = _write_config(tmp_path)

    exit_code = await cli.main(["--answers", str(answers_path), "--config", str(settings_path)])

    assert exit_code == 0
    out = capsys.readouterr().out
    assert "PASS" in out
    assert "FAIL" in out

    log_path = tmp_path / "state" / "runs.jsonl"
    assert log_path.exists()

    entry = json.loads(log_path.read_text().splitlines()[0])
    assert entry["batch"]["total"] == 2
    # git_describe/court_ref land in the right positions in the log line
    # (not swapped, not missing).
    assert entry["git_describe"] == "v0-test"
    assert entry["court_ref"] == "default"
    outcomes = {f["outcome"] for f in entry["files"]}
    assert "ClaimError" in outcomes
    error_row = next(f for f in entry["files"] if f["outcome"] == "ClaimError")
    # The full exception message reaches the artifact, not just the
    # exception's type name.
    assert "episodefile" in error_row["error"]

    # Resources still closed at the end of a normal run.
    assert parts_holder[0].refsubs_http_client.is_closed is True
    assert parts_holder[0].maparr_http_client.is_closed is True


async def test_main_preflight_failure_without_allow_degraded_exits(tmp_path, monkeypatch):
    court_doc = _court_doc("whisper-subs", {})
    build_calls: list = []
    parts_holder = _install_fake_engine(monkeypatch, court_doc, build_calls)
    _install_no_missing_tools(monkeypatch)

    run_file_calls: list = []

    async def fake_run_file(deps, resolved, local_path):
        run_file_calls.append(1)
        raise AssertionError("should never be reached")

    monkeypatch.setattr("impostarr.evaluate.runner.run_file", fake_run_file)

    media_path = tmp_path / "tv" / "Show" / "S01E01.mkv"
    settings_path = _write_config(tmp_path, workers={"transcriber": "no-such-backend"})

    with pytest.raises(SystemExit):
        await cli.main([str(media_path), "--expect", "tvdb:S01E01", "--config", str(settings_path)])

    assert build_calls  # engine WAS built -- preflight runs after
    assert run_file_calls == []
    # The refsubs HTTP client must not leak even though preflight bailed
    # before a SonarrClient was ever constructed.
    assert parts_holder[0].refsubs_http_client.is_closed is True
    assert parts_holder[0].maparr_http_client.is_closed is True


async def test_main_preflight_failure_with_allow_degraded_records_degradation(
    tmp_path, monkeypatch, capsys
):
    court_doc = _court_doc("whisper-subs", {})
    build_calls: list = []
    _install_fake_engine(monkeypatch, court_doc, build_calls)
    _install_no_missing_tools(monkeypatch)
    _install_fixed_git_describe(monkeypatch)

    series = _series()
    ep_file = _episode_file(9001, 42, "/tv/Show/S01E01.mkv")
    episode = _episode(555, 9001)
    fake_client = FakeSonarrClient([series], {42: [ep_file]}, {42: [episode]})
    _install_fake_sonarr_client(monkeypatch, fake_client)

    async def fake_run_file(deps, resolved, local_path):
        return RunOutcome(
            job_id=1, status="matched",
            verdict=Verdict(job_id=1, outcome="matched", source="auto", s_claimed=0.9, s_alt=0.1),
            ruling=None, claimed_ids=_maparr_claim(resolved),
        )

    monkeypatch.setattr("impostarr.evaluate.runner.run_file", fake_run_file)

    (tmp_path / "tv" / "Show").mkdir(parents=True)
    answers_path = tmp_path / "answers.yml"
    answers_path.write_text(
        yaml.dump(
            {"files": [{"path": str(tmp_path / "tv" / "Show" / "S01E01.mkv"), "expect": "tvdb:S01E01"}]}
        )
    )
    settings_path = _write_config(tmp_path, workers={"transcriber": "no-such-backend"})

    exit_code = await cli.main(
        ["--answers", str(answers_path), "--config", str(settings_path), "--allow-degraded"]
    )

    assert exit_code == 0
    out = capsys.readouterr().out
    assert "DEGRADED" in out

    log_path = tmp_path / "state" / "runs.jsonl"
    entry = json.loads(log_path.read_text().splitlines()[0])
    assert entry["degradations"] != []


async def test_main_court_path_forwarded_to_build_engine(tmp_path, monkeypatch):
    court_doc = _court_doc("whisper-subs", {})
    build_calls: list = []
    _install_fake_engine(monkeypatch, court_doc, build_calls)
    _install_no_missing_tools(monkeypatch)
    _install_fixed_git_describe(monkeypatch)

    series = _series()
    ep_file = _episode_file(9001, 42, "/tv/Show/S01E01.mkv")
    episode = _episode(555, 9001)
    fake_client = FakeSonarrClient([series], {42: [ep_file]}, {42: [episode]})
    _install_fake_sonarr_client(monkeypatch, fake_client)

    async def fake_run_file(deps, resolved, local_path):
        return RunOutcome(
            job_id=1, status="matched",
            verdict=Verdict(job_id=1, outcome="matched", source="auto", s_claimed=0.9, s_alt=0.1),
            ruling=None, claimed_ids=_maparr_claim(resolved),
        )

    monkeypatch.setattr("impostarr.evaluate.runner.run_file", fake_run_file)

    media_path = tmp_path / "tv" / "Show" / "S01E01.mkv"
    settings_path = _write_config(tmp_path)
    court_path = tmp_path / "court.yml"
    court_path.write_text("name: x\ncourt:\n  - expert: whisper-subs\n")

    await cli.main(
        [
            str(media_path), "--expect", "tvdb:S01E01", "--config", str(settings_path),
            "--court", str(court_path),
        ]
    )

    assert build_calls[0]["court_path"] == court_path


async def test_main_build_engine_runtime_error_wrapped_as_system_exit(tmp_path, monkeypatch):
    def fake_build_engine(settings, *, install_extensions, court_path=None):
        raise RuntimeError("failed to load court 'default': boom")

    monkeypatch.setattr("impostarr.bootstrap.build_engine", fake_build_engine)

    media_path = tmp_path / "tv" / "Show" / "S01E01.mkv"
    settings_path = _write_config(tmp_path)

    with pytest.raises(SystemExit, match="failed to load court"):
        await cli.main([str(media_path), "--expect", "tvdb:S01E01", "--config", str(settings_path)])


async def test_main_run_file_value_error_is_not_swallowed_as_a_claim_error(tmp_path, monkeypatch):
    """A bare `ValueError` out of `runner.run_file` (e.g. a pydantic
    validation failure deep inside `process_job`) must propagate, not get
    misattributed to the per-file "unresolvable expectation" handling --
    that handler is scoped to the resolution step only."""
    court_doc = _court_doc("whisper-subs", {})
    build_calls: list = []
    _install_fake_engine(monkeypatch, court_doc, build_calls)
    _install_no_missing_tools(monkeypatch)
    _install_fixed_git_describe(monkeypatch)

    series = _series()
    ep_file = _episode_file(9001, 42, "/tv/Show/S01E01.mkv")
    episode = _episode(555, 9001)
    fake_client = FakeSonarrClient([series], {42: [ep_file]}, {42: [episode]})
    _install_fake_sonarr_client(monkeypatch, fake_client)

    async def fake_run_file(deps, resolved, local_path):
        raise ValueError("pretend pydantic validation failure inside process_job")

    monkeypatch.setattr("impostarr.evaluate.runner.run_file", fake_run_file)

    media_path = tmp_path / "tv" / "Show" / "S01E01.mkv"
    settings_path = _write_config(tmp_path)

    with pytest.raises(ValueError, match="pretend pydantic validation failure"):
        await cli.main([str(media_path), "--expect", "tvdb:S01E01", "--config", str(settings_path)])


async def test_main_uncaught_run_file_error_still_prints_partial_scorecard_and_closes_resources(
    tmp_path, monkeypatch, capsys
):
    """An exception `run_file`'s own handler doesn't catch (here a plain
    `RuntimeError` -- a stand-in for a genuine engine bug) must not
    discard the scores already computed for earlier files in the batch,
    and must not leak the Sonarr client or the refsubs HTTP client."""
    court_doc = _court_doc("whisper-subs", {})
    build_calls: list = []
    parts_holder = _install_fake_engine(monkeypatch, court_doc, build_calls)
    _install_no_missing_tools(monkeypatch)
    _install_fixed_git_describe(monkeypatch)

    series = _series()
    ep_file_1 = _episode_file(9001, 42, "/tv/Show/S01E01.mkv")
    ep_file_2 = _episode_file(9002, 42, "/tv/Show/S01E02.mkv")
    episode_1 = _episode(555, 9001)
    episode_2 = _episode(556, 9002, number=2)
    fake_client = FakeSonarrClient(
        [series], {42: [ep_file_1, ep_file_2]}, {42: [episode_1, episode_2]}
    )
    _install_fake_sonarr_client(monkeypatch, fake_client)

    async def fake_run_file(deps, resolved, local_path):
        if "S01E02" in str(local_path):
            raise RuntimeError("engine exploded")
        return RunOutcome(
            job_id=1, status="matched",
            verdict=Verdict(job_id=1, outcome="matched", source="auto", s_claimed=0.9, s_alt=0.1),
            ruling=None, claimed_ids=_maparr_claim(resolved),
        )

    monkeypatch.setattr("impostarr.evaluate.runner.run_file", fake_run_file)

    (tmp_path / "tv" / "Show").mkdir(parents=True)
    answers_path = tmp_path / "answers.yml"
    answers_path.write_text(
        yaml.dump(
            {
                "files": [
                    {"path": str(tmp_path / "tv" / "Show" / "S01E01.mkv"), "expect": "tvdb:S01E01"},
                    {"path": str(tmp_path / "tv" / "Show" / "S01E02.mkv"), "expect": "tvdb:S01E02"},
                ]
            }
        )
    )
    settings_path = _write_config(tmp_path)

    with pytest.raises(RuntimeError, match="engine exploded"):
        await cli.main(["--answers", str(answers_path), "--config", str(settings_path)])

    # The first file's PASS still reached stdout and the run log despite
    # the second file's uncaught exception unwinding the loop.
    out = capsys.readouterr().out
    assert "PASS" in out

    log_path = tmp_path / "state" / "runs.jsonl"
    entry = json.loads(log_path.read_text().splitlines()[0])
    assert entry["batch"]["total"] == 1

    assert fake_client.closed is True
    assert parts_holder[0].refsubs_http_client.is_closed is True
    assert parts_holder[0].maparr_http_client.is_closed is True
