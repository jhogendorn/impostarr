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

from pathlib import Path

import httpx
import pytest
import yaml

from impostarr.dag.document import CourtDocument, CourtNode
from impostarr.evaluate import cli
from impostarr.evaluate.runner import RunOutcome
from impostarr.models import Verdict
from impostarr.sonarr.types import Episode, EpisodeFile, Series

WORKER_ID = "evaluate"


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


def test_preflight_reports_missing_ffmpeg_and_ffprobe(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    settings = cli.load_eval_settings(_write_config(tmp_path))
    court_doc = _court_doc("whisper-subs", {})

    missing = cli.preflight(settings, court_doc)

    assert "ffmpeg" in missing
    assert "ffprobe" in missing


def test_preflight_clean_when_tools_and_transcriber_and_no_llm_expert(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    settings = cli.load_eval_settings(_write_config(tmp_path))
    court_doc = _court_doc("whisper-subs", {})

    missing = cli.preflight(settings, court_doc)

    assert missing == []


def test_preflight_reports_unresolvable_transcriber(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    settings = cli.load_eval_settings(
        _write_config(tmp_path, workers={"transcriber": "no-such-backend"})
    )
    court_doc = _court_doc("whisper-subs", {})

    missing = cli.preflight(settings, court_doc)

    assert len(missing) == 1
    assert "no-such-backend" in missing[0]


def test_preflight_reports_missing_llm_key(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    settings = cli.load_eval_settings(_write_config(tmp_path))
    court_doc = _court_doc("subs-llm", {})

    missing = cli.preflight(settings, court_doc)

    assert len(missing) == 1
    assert "subs-llm" in missing[0]


def test_preflight_llm_key_satisfied_by_api_key(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    settings = cli.load_eval_settings(_write_config(tmp_path))
    court_doc = _court_doc("transcript-llm", {"api_key": "sk-real"})

    missing = cli.preflight(settings, court_doc)

    assert missing == []


def test_preflight_llm_key_satisfied_by_providers_list(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    settings = cli.load_eval_settings(_write_config(tmp_path))
    court_doc = _court_doc(
        "subs-llm",
        {"providers": [{"name": "local", "base_url": "http://x", "model": "m", "api_key": "k"}]},
    )

    missing = cli.preflight(settings, court_doc)

    assert missing == []


def test_preflight_llm_key_satisfied_by_custom_base_url_without_key(tmp_path, monkeypatch):
    # A local, keyless endpoint (e.g. Ollama) is "configured" per the
    # plugins' own check even with no api_key, as long as base_url was
    # changed from the shared default.
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    settings = cli.load_eval_settings(_write_config(tmp_path))
    court_doc = _court_doc("subs-llm", {"base_url": "http://localhost:11434/v1"})

    missing = cli.preflight(settings, court_doc)

    assert missing == []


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


class FakeEngineParts:
    def __init__(self, court_doc):
        self.court_doc = court_doc
        self.refsubs_http_client = httpx.AsyncClient()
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


def _install_fake_engine(monkeypatch, court_doc, build_calls: list):
    def fake_build_engine(settings, *, install_extensions, court_path=None):
        build_calls.append(
            {"settings": settings, "install_extensions": install_extensions, "court_path": court_path}
        )
        return FakeEngineParts(court_doc)

    monkeypatch.setattr("impostarr.bootstrap.build_engine", fake_build_engine)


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
            ruling=None, claimed_ids=resolved.episode_ids,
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


async def test_main_batch_continues_past_per_file_claim_error(tmp_path, monkeypatch, capsys):
    court_doc = _court_doc("whisper-subs", {})
    build_calls: list = []
    _install_fake_engine(monkeypatch, court_doc, build_calls)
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
            ruling=None, claimed_ids=resolved.episode_ids,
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
    import json

    entry = json.loads(log_path.read_text().splitlines()[0])
    assert entry["batch"]["total"] == 2
    outcomes = {f["outcome"] for f in entry["files"]}
    assert "ClaimError" in outcomes


async def test_main_preflight_failure_without_allow_degraded_exits(tmp_path, monkeypatch):
    court_doc = _court_doc("whisper-subs", {})
    build_calls: list = []
    _install_fake_engine(monkeypatch, court_doc, build_calls)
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
            ruling=None, claimed_ids=resolved.episode_ids,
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

    import json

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
            ruling=None, claimed_ids=resolved.episode_ids,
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
