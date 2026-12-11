from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from impostarr.llm import _JSON_REMINDER, LlmProvider
from impostarr.plugins.base import AssetBundle
from impostarr_expert_subs_llm.plugin import SubsLlmConfig, SubsLlmPlugin

from .conftest import (
    llm_response,
    make_candidate,
    make_claimed,
    make_ctx,
    maparr_episode,
    maparr_show,
)

BASE_URL = "https://llm.test/v1"
QUOTE = "hello there"  # present in the fixture subtitle text


def make_config(**overrides: Any) -> SubsLlmConfig:
    base: dict[str, Any] = {"base_url": BASE_URL, "api_key": "test-key", "model": "test-model"}
    base.update(overrides)
    return SubsLlmConfig(**base)


def write_srt(path: Path, lines: list[str]) -> None:
    blocks = []
    for i, line in enumerate(lines, start=1):
        blocks.append(f"{i}\n00:00:{i:02d},000 --> 00:00:{i + 1:02d},000\n{line}\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(blocks))


@respx.mock
async def test_match_case_single_claimed_candidate(tmp_path):
    srt = tmp_path / "S01E05.srt"
    write_srt(srt, ["hello there", "general kenobi"])
    episodes = [maparr_episode(1 * 1000 + n, 1, n) for n in range(1, 8)]
    ctx = make_ctx(maparr_show(), episodes)
    claimed = make_claimed([1005])
    assets = AssetBundle(sub_paths=[str(srt)])

    route = respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=llm_response(
            {
                "candidates": [make_candidate(["e1005"], 0.9, season=1, episode=5, quotes=["hello there"])],
                "none_of_these": False,
            }
        )
    )

    plugin = SubsLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "ok"
    assert route.call_count == 1
    assert len(result.candidates) == 1
    candidate = result.candidates[0]
    assert candidate.ident.series == "claimed"
    assert candidate.ident.episode_ids == [1005]
    assert candidate.confidence == 0.9
    assert candidate.evidence["evidence_quotes"] == [QUOTE]
    assert candidate.evidence["model"] == "test-model"
    assert candidate.evidence["source"] == "llm"


@respx.mock
async def test_mislabel_case_two_candidates_with_derived_dispute(tmp_path):
    srt = tmp_path / "S01E05.srt"
    write_srt(srt, ["hello there"])
    episodes = [maparr_episode(1 * 1000 + n, 1, n) for n in range(1, 8)]
    ctx = make_ctx(maparr_show(), episodes)
    claimed = make_claimed([1005])
    assets = AssetBundle(sub_paths=[str(srt)])

    respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=llm_response(
            {
                "candidates": [
                    make_candidate(["e1007"], 0.8, season=1, episode=7, quotes=["hello there"])
                ],
                "none_of_these": False,
            }
        )
    )

    plugin = SubsLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "ok"
    by_episodes = {tuple(c.ident.episode_ids): c for c in result.candidates}
    assert set(by_episodes) == {(1007,), (1005,)}
    assert by_episodes[(1007,)].confidence == 0.8
    assert by_episodes[(1005,)].confidence == pytest.approx(0.2)
    assert by_episodes[(1005,)].ident.series == "claimed"
    assert by_episodes[(1005,)].evidence["derived"] is True
    assert by_episodes[(1005,)].evidence["top_confidence"] == 0.8


@respx.mock
async def test_multi_ref_candidate_maps_multiple_episode_numbers(tmp_path):
    srt = tmp_path / "S01E05E06.srt"
    write_srt(srt, ["hello there"])
    episodes = [maparr_episode(1 * 1000 + n, 1, n) for n in range(1, 8)]
    ctx = make_ctx(maparr_show(), episodes)
    claimed = make_claimed([1005, 1006])
    assets = AssetBundle(sub_paths=[str(srt)])

    respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=llm_response(
            {
                "candidates": [
                    {
                        "refs": ["e1005", "e1006"],
                        "confidence": 0.7,
                        "season": None,
                        "episode": None,
                        "numbering_convention": "aired",
                        "evidence_quotes": ["hello there"],
                    }
                ],
                "none_of_these": False,
            }
        )
    )

    plugin = SubsLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "ok"
    assert len(result.candidates) == 1
    candidate = result.candidates[0]
    assert candidate.ident.episode_ids == [1005, 1006]
    assert candidate.confidence == 0.7


@respx.mock
async def test_cross_season_multi_ref_candidate_survives_intact(tmp_path):
    # A whole-series roster lets the model return refs spanning two
    # seasons. Under contract v1 that candidate was dropped: CandidateIdent
    # carried one season, so [S1E10, S2E01] would have collapsed into a
    # real-but-wrong S1E01. Contract v2's ids have no season to collapse,
    # so the span now travels through exactly as the model meant it.
    srt = tmp_path / "S01E10.srt"
    write_srt(srt, ["hello there"])
    episodes = [maparr_episode(1 * 1000 + n, 1, n) for n in range(1, 11)] + [maparr_episode(2 * 1000 + 1, 2, 1)]
    ctx = make_ctx(maparr_show(), episodes)
    claimed = make_claimed([1010])
    assets = AssetBundle(sub_paths=[str(srt)])

    respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=llm_response(
            {
                "candidates": [
                    {
                        "refs": ["e1010", "e2001"],
                        "confidence": 0.7,
                        "season": None,
                        "episode": None,
                        "numbering_convention": "aired",
                        "evidence_quotes": ["hello there"],
                    }
                ],
                "none_of_these": False,
            }
        )
    )

    plugin = SubsLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "ok"
    [candidate] = [c for c in result.candidates if len(c.ident.episode_ids) == 2]
    assert candidate.ident.episode_ids == [1010, 2001]
    assert candidate.confidence == 0.7


@respx.mock
async def test_cross_season_multi_ref_does_not_disturb_other_candidates(tmp_path):
    # Same span, alongside a single-ref candidate: both become real
    # Candidates, keyed by their own id sets. The single-ref one covers the
    # claimed episode, so no derived dispute is appended.
    srt = tmp_path / "S01E10.srt"
    write_srt(srt, ["hello there"])
    episodes = [maparr_episode(1 * 1000 + n, 1, n) for n in range(1, 11)] + [maparr_episode(2 * 1000 + 1, 2, 1)]
    ctx = make_ctx(maparr_show(), episodes)
    claimed = make_claimed([1010])
    assets = AssetBundle(sub_paths=[str(srt)])

    respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=llm_response(
            {
                "candidates": [
                    {
                        "refs": ["e1010", "e2001"],
                        "confidence": 0.9,
                        "season": None,
                        "episode": None,
                        "numbering_convention": "aired",
                        "evidence_quotes": ["hello there"],
                    },
                    make_candidate(["e1010"], 0.6, season=1, episode=10, quotes=["hello there"]),
                ],
                "none_of_these": False,
            }
        )
    )

    plugin = SubsLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "ok"
    assert [c.ident.episode_ids for c in result.candidates] == [[1010, 2001], [1010]]
    assert [c.confidence for c in result.candidates] == [0.9, 0.6]


@respx.mock
async def test_derived_dispute_anchors_on_max_confidence_not_rank_order(tmp_path):
    # Rank order is unverified model self-report; the derived dispute must
    # anchor on the actual highest confidence among usable candidates, not
    # whichever one happened to be listed first.
    srt = tmp_path / "S01E05.srt"
    write_srt(srt, ["hello there"])
    episodes = [maparr_episode(1 * 1000 + n, 1, n) for n in range(1, 8)]
    ctx = make_ctx(maparr_show(), episodes)
    claimed = make_claimed([1005])
    assets = AssetBundle(sub_paths=[str(srt)])

    respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=llm_response(
            {
                "candidates": [
                    make_candidate(["e1007"], 0.4, season=1, episode=7, quotes=["hello there"]),
                    make_candidate(["e1003"], 0.9, season=1, episode=3, quotes=["hello there"]),
                ],
                "none_of_these": False,
            }
        )
    )

    plugin = SubsLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "ok"
    by_episodes = {tuple(c.ident.episode_ids): c for c in result.candidates}
    assert set(by_episodes) == {(1007,), (1003,), (1005,)}
    assert by_episodes[(1005,)].confidence == pytest.approx(0.1)
    assert by_episodes[(1005,)].evidence["top_confidence"] == 0.9


@respx.mock
async def test_declared_numbers_recorded_not_penalized(tmp_path):
    srt = tmp_path / "S01E05.srt"
    write_srt(srt, ["hello there"])
    episodes = [maparr_episode(1 * 1000 + n, 1, n) for n in range(1, 8)]
    ctx = make_ctx(maparr_show(), episodes)
    claimed = make_claimed([1005])
    assets = AssetBundle(sub_paths=[str(srt)])

    # Model picks the right ref (e1005) but declares the wrong number for it.
    respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=llm_response(
            {
                "candidates": [make_candidate(["e1005"], 0.9, season=1, episode=4, quotes=["hello there"])],
                "none_of_these": False,
            }
        )
    )

    plugin = SubsLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "ok"
    candidate = result.candidates[0]
    assert candidate.ident.episode_ids == [1005]
    # The declaration is self-reported in a convention only the model
    # knows: recorded verbatim for humans, never compared against any
    # system's numbering on the ref's maparr document, never a confidence
    # input (the old 0.8x penalty fired on correct picks throughout the
    # ground-truth season).
    assert candidate.confidence == 0.9
    assert candidate.evidence["declared"] == {
        "season": 1,
        "episode": 4,
        "source": "declared",
        "convention_per_model": "aired",
    }


@respx.mock
async def test_empty_candidates_none_of_these_true_abstains(tmp_path):
    srt = tmp_path / "S01E05.srt"
    write_srt(srt, ["hello there"])
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 5, 1, 5)])
    claimed = make_claimed([1005])
    assets = AssetBundle(sub_paths=[str(srt)])

    respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=llm_response({"candidates": [], "none_of_these": True})
    )

    plugin = SubsLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "abstain"
    assert result.reason == "LLM: none of these episodes"


@respx.mock
async def test_empty_candidates_without_none_of_these_abstains(tmp_path):
    srt = tmp_path / "S01E05.srt"
    write_srt(srt, ["hello there"])
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 5, 1, 5)])
    claimed = make_claimed([1005])
    assets = AssetBundle(sub_paths=[str(srt)])

    respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=llm_response({"candidates": [], "none_of_these": False})
    )

    plugin = SubsLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "abstain"
    assert result.reason == "LLM returned no candidates"


@respx.mock
async def test_malformed_json_then_retry_succeeds(tmp_path):
    srt = tmp_path / "S01E05.srt"
    write_srt(srt, ["hello there"])
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 5, 1, 5)])
    claimed = make_claimed([1005])
    assets = AssetBundle(sub_paths=[str(srt)])

    bad_response = httpx.Response(200, json={"choices": [{"message": {"content": "not json"}}]})
    good_response = llm_response(
        {
            "candidates": [make_candidate(["e1005"], 0.7, season=1, episode=5, quotes=["hello there"])],
            "none_of_these": False,
        }
    )
    route = respx.post(f"{BASE_URL}/chat/completions").mock(
        side_effect=[bad_response, good_response]
    )

    plugin = SubsLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "ok"
    assert route.call_count == 2
    second_body = json.loads(route.calls[1].request.content)
    messages = second_body["messages"]
    reminder_idx = next(i for i, m in enumerate(messages) if _JSON_REMINDER in m["content"])
    assistant_idx = next(i for i, m in enumerate(messages) if m["role"] == "assistant")
    assert messages[assistant_idx]["content"] == "not json"
    assert assistant_idx < reminder_idx


@respx.mock
async def test_malformed_json_twice_returns_error(tmp_path):
    srt = tmp_path / "S01E05.srt"
    write_srt(srt, ["hello there"])
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 5, 1, 5)])
    claimed = make_claimed([1005])
    assets = AssetBundle(sub_paths=[str(srt)])

    bad_response = httpx.Response(200, json={"choices": [{"message": {"content": "not json"}}]})
    route = respx.post(f"{BASE_URL}/chat/completions").mock(
        side_effect=[bad_response, bad_response]
    )

    plugin = SubsLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "error"
    assert result.reason
    assert route.call_count == 2


async def test_abstain_when_no_sub_paths():
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 1, 1, 1)])
    claimed = make_claimed([1001])
    assets = AssetBundle(sub_paths=[])

    plugin = SubsLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "abstain"
    assert result.reason == "no embedded subtitles"


async def test_abstain_when_only_image_subs(tmp_path):
    sup = tmp_path / "S01E01.sup"
    sup.write_bytes(b"binary pgs data")
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 1, 1, 1)])
    claimed = make_claimed([1001])
    assets = AssetBundle(sub_paths=[str(sup)])

    plugin = SubsLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "abstain"
    assert result.reason == "PGS/VobSub OCR not supported in PoC"


async def test_abstain_when_no_llm_configured(tmp_path):
    srt = tmp_path / "S01E01.srt"
    write_srt(srt, ["hi"])
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 1, 1, 1)])
    claimed = make_claimed([1001])
    assets = AssetBundle(sub_paths=[str(srt)])

    plugin = SubsLlmPlugin(SubsLlmConfig())  # default base_url, no api_key
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "abstain"
    assert result.reason == "no LLM configured"


@respx.mock
async def test_prompt_contains_whole_series_titles_and_synopses(tmp_path):
    # Roster is whole-series, not scoped to the claimed season -- season 2
    # titles must appear even though the file is claimed as S01E02.
    srt = tmp_path / "S01E02.srt"
    write_srt(srt, ["hello there"])
    episodes = [maparr_episode(1 * 1000 + n, 1, n, title=f"Title {n}", synopsis=f"Synopsis {n}") for n in range(1, 4)]
    episodes += [maparr_episode(2 * 1000 + 1, 2, 1, title="Season 2 Opener", synopsis="A new season begins.")]
    ctx = make_ctx(maparr_show(), episodes)
    claimed = make_claimed([1002])
    assets = AssetBundle(sub_paths=[str(srt)])

    route = respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=llm_response(
            {
                "candidates": [make_candidate(["e1002"], 0.5, season=1, episode=2, quotes=["hello there"])],
                "none_of_these": False,
            }
        )
    )

    plugin = SubsLlmPlugin(make_config())
    await plugin.identify(claimed, assets, ctx)

    body = json.loads(route.calls[0].request.content)
    system_prompt = body["messages"][0]["content"]
    assert body["messages"][0]["role"] == "system"
    assert body["messages"][1]["role"] == "user"
    assert body["messages"][1]["content"] == "hello there"
    assert "Title 1" in system_prompt
    assert "Synopsis 1" in system_prompt
    assert "Title 2" in system_prompt
    assert "Title 3" in system_prompt
    assert "Season 2 Opener" in system_prompt


@respx.mock
async def test_response_format_is_strict_json_schema(tmp_path):
    srt = tmp_path / "S01E05.srt"
    write_srt(srt, ["hello there"])
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 5, 1, 5)])
    claimed = make_claimed([1005])
    assets = AssetBundle(sub_paths=[str(srt)])

    route = respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=llm_response(
            {
                "candidates": [make_candidate(["e1005"], 0.5, season=1, episode=5, quotes=["hello there"])],
                "none_of_these": False,
            }
        )
    )

    plugin = SubsLlmPlugin(make_config())
    await plugin.identify(claimed, assets, ctx)

    body = json.loads(route.calls[0].request.content)
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["strict"] is True


@respx.mock
async def test_http_500_returns_error(tmp_path):
    # A persistent 5xx (still 5xx after LlmClient's one built-in retry)
    # exhausts the single configured provider -> surfaces as an error.
    srt = tmp_path / "S01E05.srt"
    write_srt(srt, ["hello there"])
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 5, 1, 5)])
    claimed = make_claimed([1005])
    assets = AssetBundle(sub_paths=[str(srt)])

    route = respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=httpx.Response(500, text="boom")
    )

    plugin = SubsLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "error"
    assert result.reason
    assert route.call_count == 2


@respx.mock
async def test_empty_choices_returns_error_not_raise(tmp_path):
    srt = tmp_path / "S01E05.srt"
    write_srt(srt, ["hello there"])
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 5, 1, 5)])
    claimed = make_claimed([1005])
    assets = AssetBundle(sub_paths=[str(srt)])

    respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=httpx.Response(200, json={"choices": []})
    )

    plugin = SubsLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "error"
    assert result.reason


@respx.mock
async def test_unresolvable_ref_dropped_falls_back_to_derived_dispute(tmp_path):
    # identify_episode drops a candidate whose ref doesn't resolve; if that
    # leaves candidates empty, the plugin still abstains (no top candidate).
    srt = tmp_path / "S01E05.srt"
    write_srt(srt, ["hello there"])
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 5, 1, 5)])
    claimed = make_claimed([1005])
    assets = AssetBundle(sub_paths=[str(srt)])

    respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=llm_response(
            {
                "candidates": [make_candidate(["e9999"], 0.9, season=1, episode=5, quotes=["hello there"])],
                "none_of_these": False,
            }
        )
    )

    plugin = SubsLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "abstain"
    assert result.reason == "LLM returned no candidates"


@respx.mock
async def test_providers_list_takes_precedence_and_falls_through(tmp_path):
    # `providers` set -> base_url/model/api_key are ignored; the first
    # provider is unavailable (429) so the second one serves the request,
    # and its response-body model is recorded in evidence with the failed
    # attempt recorded in provenance.
    srt = tmp_path / "S01E05.srt"
    write_srt(srt, ["hello there"])
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 5, 1, 5)])
    claimed = make_claimed([1005])
    assets = AssetBundle(sub_paths=[str(srt)])

    respx.post("https://primary.test/v1/chat/completions").mock(return_value=httpx.Response(429))
    respx.post("https://backup.test/v1/chat/completions").mock(
        return_value=llm_response(
            {
                "candidates": [make_candidate(["e1005"], 0.6, season=1, episode=5, quotes=["hello there"])],
                "none_of_these": False,
            },
            model="model-2",
        )
    )

    config = make_config(
        providers=[
            LlmProvider(name="primary", base_url="https://primary.test/v1", model="model-1"),
            LlmProvider(name="backup", base_url="https://backup.test/v1", model="model-2"),
        ]
    )
    plugin = SubsLlmPlugin(config)
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "ok"
    candidate = result.candidates[0]
    assert candidate.evidence["model"] == "model-2"
    assert candidate.evidence["provider"] == "backup"
    assert candidate.evidence["attempts"] == [{"provider": "primary", "error": "primary: HTTP 429"}]


async def test_malformed_episode_dict_never_raises_out_of_identify(tmp_path):
    # build_episode_roster fails loudly (KeyError) on a Sonarr episode dict
    # missing a required key -- identify() must never raise regardless, so
    # the roster build has to happen inside the never-raises try/except.
    srt = tmp_path / "S01E05.srt"
    write_srt(srt, ["hello there"])
    ctx = make_ctx(maparr_show(), [{"id": 1005, "season_number": 1}])  # missing episode_number
    claimed = make_claimed([1005])
    assets = AssetBundle(sub_paths=[str(srt)])

    plugin = SubsLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "error"
    assert result.reason


@respx.mock
async def test_omits_authorization_header_when_api_key_empty(tmp_path):
    srt = tmp_path / "S01E05.srt"
    write_srt(srt, ["hello there"])
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 5, 1, 5)])
    claimed = make_claimed([1005])
    assets = AssetBundle(sub_paths=[str(srt)])

    route = respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=llm_response(
            {
                "candidates": [make_candidate(["e1005"], 0.5, season=1, episode=5, quotes=["hello there"])],
                "none_of_these": False,
            }
        )
    )

    plugin = SubsLlmPlugin(make_config(api_key=""))
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "ok"
    assert "authorization" not in {h.lower() for h in route.calls[0].request.headers}


async def _sent_cues(tmp_path, n, **cfg):
    srt = tmp_path / "S01E01.srt"
    write_srt(srt, [f"cue number {i}" for i in range(n)])
    ctx = make_ctx(maparr_show(), [maparr_episode(1001, 1, 1)])
    route = respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=llm_response(
            {"candidates": [make_candidate(["e1001"], 0.5, season=1, episode=1, quotes=["hello there"])],
             "none_of_these": False}
        )
    )
    plugin = SubsLlmPlugin(make_config(**cfg))
    result = await plugin.identify(make_claimed([1001]), AssetBundle(sub_paths=[str(srt)]), ctx)
    return result, json.loads(route.calls[0].request.content)["messages"][1]["content"]


@respx.mock
async def test_whole_subtitle_file_sent_under_budget(tmp_path):
    result, user = await _sent_cues(tmp_path, 300)
    ev = result.candidates[0].evidence
    assert ev["cue_count"] == 300 and ev["cue_total"] == 300
    assert "cue number 299" in user and "[...]" not in user


@respx.mock
async def test_over_budget_sends_four_spaced_blocks_not_the_head(tmp_path):
    result, user = await _sent_cues(tmp_path, 1000, max_cues=100)
    ev = result.candidates[0].evidence
    assert ev["cue_count"] == 100 and ev["cue_total"] == 1000
    assert user.count("\n[...]\n") == 3
    assert "cue number 0\n" in user and "cue number 999" in user
    assert "cue number 500\n" not in user


SYNOPSIS_ECHO = "Stan becomes convinced his neighbour is a Russian spy and enlists Roger"


async def _identify_with_quotes(tmp_path, claimed_ids, picks, **cfg):
    srt = tmp_path / "S01E01.srt"
    write_srt(srt, ["hello there", "general kenobi"])
    ctx = make_ctx(maparr_show(), [maparr_episode(1000 + n, 1, n) for n in range(1, 8)])
    respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=llm_response({"candidates": picks, "none_of_these": False})
    )
    plugin = SubsLlmPlugin(make_config(**cfg))
    return await plugin.identify(make_claimed(claimed_ids), AssetBundle(sub_paths=[str(srt)]), ctx)


@respx.mock
async def test_synopsis_echo_quotes_are_recorded_not_discounted_by_default(tmp_path):
    pick = make_candidate(["e1003"], 0.95, season=1, episode=3, quotes=[SYNOPSIS_ECHO])
    result = await _identify_with_quotes(tmp_path, [1003], [pick])
    (c,) = result.candidates
    assert c.confidence == 0.95 and c.evidence["unverified_quotes"] == [SYNOPSIS_ECHO]


@respx.mock
async def test_verified_quote_leaves_confidence_alone(tmp_path):
    pick = make_candidate(["e1003"], 0.95, season=1, episode=3, quotes=["General Kenobi!"])
    (c,) = (await _identify_with_quotes(tmp_path, [1003], [pick])).candidates
    assert c.confidence == 0.95 and "unverified_quotes" not in c.evidence


@respx.mock
async def test_discount_option_discounts_and_annotates(tmp_path):
    pick = make_candidate(["e1003"], 0.95, season=1, episode=3, quotes=[SYNOPSIS_ECHO])
    result = await _identify_with_quotes(tmp_path, [1003], [pick], unverified_quote_discount=0.5)
    (c,) = result.candidates
    assert c.confidence == pytest.approx(0.475)
    assert c.evidence["unverified_quotes"] == [SYNOPSIS_ECHO]


@respx.mock
async def test_derived_claimed_candidate_uses_discounted_alternate(tmp_path):
    # An unsupported assertion refutes the claim only as strongly as it is supported.
    pick = make_candidate(["e1003"], 0.9, season=1, episode=3, quotes=[SYNOPSIS_ECHO])
    result = await _identify_with_quotes(tmp_path, [1005], [pick], unverified_quote_discount=0.5)
    asserted, derived = result.candidates
    assert asserted.confidence == pytest.approx(0.45)
    assert derived.evidence["derived"] is True
    assert derived.confidence == pytest.approx(0.55)
    assert "unverified_quotes" not in derived.evidence
