"""End-to-end smoke test for the evaluate harness.

Drives the real `cli.main([...])` argparse path -- not internals -- over
one piece of real ffmpeg-generated fixture media, a fake Sonarr (respx over
the real `SonarrClient`), and a fake-expert court, exactly as an operator
would invoke `python -m impostarr.evaluate`. This is the harness's own
integration test: every other `tests/evaluate/*` module tests one layer in
isolation (`answers`/`claims`/`runner`/`scorecard`/`cli` orchestration with
`runner.run_file`/`bootstrap.build_engine` stubbed out); this one runs
`process_job` for real, through the whole asset-extraction -> court ->
routing -> verdict -> scorecard -> run-log pipeline -- including the
frame-sampling/dupe-detection stage, which a too-short fixture clip can
silently skip rather than fail loudly (see `_make_fixture_video`'s
docstring), so the test also pins a `frames`-type `Asset` row existing
after run 1 rather than trusting the PASS outcome alone to prove that
stage ran.

Gated like `tests/assets/`'s ffmpeg-dependent tests (see
`tests/assets/conftest.py`/`test_extract.py`): skipped at import time when
ffmpeg/ffprobe aren't on PATH. Media is a tiny (4s) lavfi-generated clip,
built locally rather than reusing `tests/assets/conftest.py`'s
session-scoped `test_video` fixture -- that fixture lives under
`tests/assets/` and pytest only makes a directory's `conftest.py` fixtures
visible to that directory and its subdirectories, not siblings.

**Plugin injection.** `bootstrap.build_engine` has no registry-injection
parameter -- it always discovers experts via the real
`plugins.loader.load_plugins()` entry-point scan (Task 1's extraction is a
pure lift of `main.py`'s wiring, deliberately with no test seam of its
own). The seam used here is `load_plugins` monkeypatching: patch the name
`impostarr.bootstrap.load_plugins` binds to (the same "patch the imported
name at its call site" pattern `tests/evaluate/test_cli.py` uses for
`impostarr.bootstrap.build_engine`, and `tests/test_court_loader.py` uses
for `loader_mod._distributions` -- monkeypatching a module-level loader
function is this codebase's established way to inject a fake registry
without threading a parameter through the composition root). `load_judges`
is left real: harmless, since the fake court never references a judge
node.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
import respx
import yaml
from sqlalchemy import select

from impostarr import bootstrap
from impostarr.db import init_db, make_session_factory
from impostarr.evaluate import cli
from impostarr.models import Asset
from impostarr.plugins.base import (
    AssetBundle,
    Candidate,
    CandidateIdent,
    ClaimedIdent,
    IdentifierPlugin,
    PluginResult,
    SeriesContext,
)
from impostarr.plugins.loader import LoadedPlugin

if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
    pytest.skip("ffmpeg/ffprobe not found on PATH", allow_module_level=True)

BASE_URL = "http://sonarr.test:8989"
API_URL = f"{BASE_URL}/api/v3"
MAPARR_URL = "http://maparr.test"
MAPARR_API = f"{MAPARR_URL}/api/v1"

SERIES_ID = 42
EPISODE_FILE_ID = 9001
EPISODE_ID = 555
# maparr's ids differ from Sonarr's (series 42, episode 555): the scorecard
# compares maparr ids on both sides, so identical ids here would hide an
# expectation resolved against Sonarr.
MAPARR_SHOW_ID = 7
MAPARR_EPISODE_ID = 777


class FakeEvalExpert(IdentifierPlugin):
    """A minimal, always-correct `IdentifierPlugin`: reports the claimed
    episode with confidence 0.95 (above `Thresholds.quarantine`'s default
    0.8, so `scoring.route()` returns `matched`) -- enough to exercise the
    real court/routing machinery without pulling in ffmpeg-adjacent
    dependencies (LLM providers, whisper) the e2e test has no business
    needing. Mirrors `tests/plugins/fake_plugin.py`'s `FakePlugin` shape."""

    name = "eval-fake-expert"
    version = "1.0.0"
    contract_version = 2
    config_model = None

    async def identify(
        self, claimed: ClaimedIdent, assets: AssetBundle, ctx: SeriesContext
    ) -> PluginResult:
        del assets, ctx
        return PluginResult(
            status="ok",
            candidates=[
                Candidate(
                    confidence=0.95,
                    ident=CandidateIdent(
                        series="claimed", episode_ids=list(claimed.episode_ids)
                    ),
                    evidence={},
                )
            ],
        )


def _make_fixture_video(path: Path, duration_s: int = 4) -> None:
    """A tiny lavfi-generated mkv (video + audio, no subtitle stream --
    `pipeline._stage_subs` handles a zero-subtitle-stream file cleanly, so
    there is nothing to gain here from `tests/assets/conftest.py`'s SRT
    stream).

    `duration_s=4` is a measured floor, not a stylistic round number: a
    2s@10fps clip made `extract.sample_frames` request `FRAME_SAMPLE_N=16`
    evenly-spaced timestamps that ran past the last frame ffmpeg actually
    produced, raising `ExtractError`. `pipeline._stage_frames` swallows
    that into `(None, None)` rather than failing the job -- so the job
    still reaches `matched` with no visible error, while frame hashing,
    `_check_duplicates`, and the phash-corpus write are all silently
    skipped. 4s fixes it (a `frames`-type `Asset` row and `frame_hashes`
    row both persist, and `_check_duplicates` actually runs -- see this
    test's post-run-1 assertion) with no measurable ffmpeg-generation-time
    cost over 2s.
    """
    proc = subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", f"testsrc2=duration={duration_s}:size=320x240:rate=10",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration_s}",
            "-c:v", "libx264", "-c:a", "aac",
            str(path),
        ],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg fixture generation failed: {proc.stderr}")


def _register_fake_sonarr(media_path: Path) -> None:
    series_json = {
        "id": SERIES_ID, "title": "Show", "tvdbId": 1, "imdbId": None, "tmdbId": None,
        "titleSlug": "show", "path": "/tv/Show",
    }
    episode_file_json = {
        "id": EPISODE_FILE_ID, "seriesId": SERIES_ID, "path": "/tv/Show/S01E01.mkv",
        "size": media_path.stat().st_size, "quality": {}, "languages": [],
    }
    episode_json = {
        "id": EPISODE_ID, "seasonNumber": 1, "episodeNumber": 1,
        "episodeFileId": EPISODE_FILE_ID, "hasFile": True,
    }
    respx.get(f"{API_URL}/series").mock(return_value=httpx.Response(200, json=[series_json]))
    respx.get(f"{API_URL}/series/{SERIES_ID}").mock(
        return_value=httpx.Response(200, json=series_json)
    )
    respx.get(f"{API_URL}/episodefile").mock(
        return_value=httpx.Response(200, json=[episode_file_json])
    )
    respx.get(f"{API_URL}/episode").mock(return_value=httpx.Response(200, json=[episode_json]))


def _register_fake_maparr() -> None:
    """Spec-shaped show/episode documents for the same show the fake Sonarr
    serves, mapped back to it through `alt.sonarr.main`."""
    show_doc = {
        "id": MAPARR_SHOW_ID,
        "numbering": "tvdb",
        "title": "Show",
        "synopsis": None,
        "episodes": 1,
        "alt": {
            "tvdb": {"id": 1, "join": "spine"},
            "sonarr": {"main": {"id": SERIES_ID, "join": "spine"}},
        },
    }
    episode_doc = {
        "id": MAPARR_EPISODE_ID,
        "show": MAPARR_SHOW_ID,
        "numbering": "tvdb",
        "season": 1,
        "episode": 1,
        "title": "Pilot",
        "synopsis": None,
        "aka": [],
        "alt": {
            "tvdb": {"id": 501, "season": 1, "episode": 1, "join": "spine"},
            "sonarr": {"main": {"id": EPISODE_ID, "join": "spine"}},
        },
        "resources": {},
    }
    respx.get(f"{MAPARR_API}/health").mock(return_value=httpx.Response(200, json={"ok": True}))
    respx.get(f"{MAPARR_API}/show/").mock(return_value=httpx.Response(200, json=[show_doc]))
    respx.get(f"{MAPARR_API}/show/{MAPARR_SHOW_ID}").mock(
        return_value=httpx.Response(200, json=show_doc)
    )

    def episodes_of_show(request: httpx.Request) -> httpx.Response:
        # No query: the whole listing. With one: only a matching document,
        # as maparr would answer -- `tvdb:S01E02` must find nothing.
        raw = request.url.params.get("query")
        if raw is not None:
            wanted = json.loads(raw)["alt"]["tvdb"]
            if {k: episode_doc["alt"]["tvdb"][k] for k in wanted} != wanted:
                return httpx.Response(200, json=[])
        return httpx.Response(200, json=[episode_doc])

    respx.get(f"{MAPARR_API}/show/{MAPARR_SHOW_ID}/episode/").mock(side_effect=episodes_of_show)
    respx.get(f"{MAPARR_API}/episode/").mock(
        return_value=httpx.Response(200, json=[episode_doc])
    )
    respx.get(f"{MAPARR_API}/episode/{MAPARR_EPISODE_ID}").mock(
        return_value=httpx.Response(200, json=episode_doc)
    )


@respx.mock
async def test_evaluate_e2e_single_file_pass_then_second_run_cached(
    tmp_path, monkeypatch, capsys
):
    tv_dir = tmp_path / "tv" / "Show"
    tv_dir.mkdir(parents=True)
    media_path = tv_dir / "S01E01.mkv"
    _make_fixture_video(media_path)

    _register_fake_sonarr(media_path)
    _register_fake_maparr()

    court_path = tmp_path / "court.yml"
    court_path.write_text("name: eval-e2e-court\ncourt:\n  - expert: eval-fake-expert\n")

    monkeypatch.setattr(
        bootstrap, "load_plugins",
        lambda: [LoadedPlugin(plugin=FakeEvalExpert(), config=None)],
    )

    config_path = tmp_path / "config.yml"
    config_path.write_text(
        yaml.dump(
            {
                "state_dir": str(tmp_path / "state"),
                "sonarr": [
                    {
                        "name": "main",
                        "url": BASE_URL,
                        "api_key": "test-key",
                        "staging_dir": str(tmp_path / "staging"),
                        "path_mappings": [{"sonarr": "/tv", "local": str(tmp_path / "tv")}],
                    }
                ],
                "workers": {"transcriber": "none"},
                "maparr": {"url": MAPARR_URL},
            }
        )
    )
    answers_path = tmp_path / "answers.yml"
    answers_path.write_text(
        yaml.dump({"files": [{"path": str(media_path), "expect": "tvdb:S01E01"}]})
    )

    argv = [
        "--answers", str(answers_path),
        "--config", str(config_path),
        "--court", str(court_path),
        "--allow-degraded",
    ]
    log_path = tmp_path / "state" / "runs.jsonl"

    exit_code = await cli.main(argv)

    assert exit_code == 0
    out = capsys.readouterr().out
    assert "PASS" in out

    lines = log_path.read_text().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["degradations"] == []  # NullTranscriber actually resolved -- no waived prereqs
    assert entry["batch"] == {
        "total": 1, "passed": 1,
        "confusion": {"PASS": {"matched": 1}, "FAIL": {}},
        "expert_accuracy": entry["batch"]["expert_accuracy"],
        "duration_s": entry["batch"]["duration_s"],
        "tokens_in": 0, "tokens_out": 0, "cost": 0.0,
    }
    [file_entry] = entry["files"]
    assert file_entry["outcome"] == "matched"
    assert file_entry["passed"] is True
    [expert_entry] = file_entry["experts"]
    assert expert_entry["plugin"] == "eval-fake-expert"
    assert expert_entry["correct"] is True
    assert expert_entry["cached"] is False

    # Pin that the frame-sampling stage actually ran (not silently skipped
    # per _make_fixture_video's docstring): a frames-type Asset row must
    # exist in the scratch DB after run 1, independent of whatever the
    # verdict/scorecard say.
    settings = cli.load_eval_settings(config_path)
    engine = init_db(settings)
    with make_session_factory(engine)() as session:
        frame_rows = session.execute(select(Asset).where(Asset.type == "frames")).scalars().all()
    assert frame_rows, "expected at least one 'frames' Asset row after run 1"

    # Second run over the same file/config: the executor's plugin-result
    # cache (keyed by job_id + input_fingerprint, itself derived from the
    # unchanged asset fingerprints) is hit, so the expert node reports
    # cached=True this time -- the spec's "Staleness visibility" contract.
    exit_code_2 = await cli.main(argv)

    assert exit_code_2 == 0
    out_2 = capsys.readouterr().out
    assert "PASS" in out_2

    lines_2 = log_path.read_text().splitlines()
    assert len(lines_2) == 2
    entry_2 = json.loads(lines_2[1])
    assert entry_2["degradations"] == []
    [file_entry_2] = entry_2["files"]
    assert file_entry_2["outcome"] == "matched"
    assert file_entry_2["passed"] is True
    [expert_entry_2] = file_entry_2["experts"]
    assert expert_entry_2["cached"] is True

    # Third run: the single-file form (`FILE --expect ...`) against the
    # same real engine -- proves that path works end to end too, and that
    # (per cli.py's docstring) it never appends to runs.jsonl, unlike the
    # --answers form above.
    argv_single = [
        str(media_path), "--expect", f"maparr:{MAPARR_EPISODE_ID}",
        "--config", str(config_path),
        "--court", str(court_path),
        "--allow-degraded",
    ]
    exit_code_3 = await cli.main(argv_single)

    assert exit_code_3 == 0
    out_3 = capsys.readouterr().out
    assert "PASS" in out_3

    lines_3 = log_path.read_text().splitlines()
    assert len(lines_3) == 2  # single-file form leaves the run log untouched

    # A number maparr has no episode for is a per-file error, not a PASS.
    argv_wrong = [
        str(media_path), "--expect", "tvdb:S01E02",
        "--config", str(config_path),
        "--court", str(court_path),
        "--allow-degraded",
    ]
    assert await cli.main(argv_wrong) == 0
    captured = capsys.readouterr()
    assert "does not resolve" in captured.err
    assert "PASS" not in captured.out
