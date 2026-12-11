from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import respx

from impostarr.llm import _JSON_REMINDER, LlmProvider
from impostarr.plugins.base import AssetBundle
from impostarr_expert_transcript_llm.plugin import TranscriptLlmConfig, TranscriptLlmPlugin

from .conftest import (
    llm_response,
    make_candidate,
    make_claimed,
    make_ctx,
    maparr_episode,
    maparr_show,
)

BASE_URL = "https://llm.test/v1"
QUOTE = "line 3"  # present in the fixture transcript


def make_config(**overrides: Any) -> TranscriptLlmConfig:
    base: dict[str, Any] = {"base_url": BASE_URL, "api_key": "test-key", "model": "test-model"}
    base.update(overrides)
    return TranscriptLlmConfig(**base)


def make_transcript(lines: list[str], language: str = "en") -> dict[str, Any]:
    return {
        "segments": [
            {"start": i * 2.0, "end": i * 2.0 + 1.5, "text": line} for i, line in enumerate(lines)
        ],
        "language": language,
    }


@respx.mock
async def test_match_case_single_claimed_candidate():
    transcript = make_transcript([f"line {i}" for i in range(25)])
    episodes = [maparr_episode(1 * 1000 + n, 1, n) for n in range(1, 8)]
    ctx = make_ctx(maparr_show(), episodes)
    claimed = make_claimed([1005])
    assets = AssetBundle(transcript=transcript)

    route = respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=llm_response(
            {"candidates": [make_candidate(["e1005"], 0.9, season=1, episode=5, quotes=["line 3"])],
             "none_of_these": False}
        )
    )

    plugin = TranscriptLlmPlugin(make_config())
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
    assert candidate.evidence["segment_count"] == 25


@respx.mock
async def test_mislabel_case_two_candidates_with_derived_dispute():
    transcript = make_transcript([f"line {i}" for i in range(25)])
    episodes = [maparr_episode(1 * 1000 + n, 1, n) for n in range(1, 8)]
    ctx = make_ctx(maparr_show(), episodes)
    claimed = make_claimed([1005])
    assets = AssetBundle(transcript=transcript)

    respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=llm_response(
            {"candidates": [make_candidate(["e1007"], 0.8, season=1, episode=7, quotes=["line 3"])],
             "none_of_these": False}
        )
    )

    plugin = TranscriptLlmPlugin(make_config())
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
async def test_multi_ref_candidate_maps_multiple_episode_numbers():
    transcript = make_transcript([f"line {i}" for i in range(25)])
    episodes = [maparr_episode(1 * 1000 + n, 1, n) for n in range(1, 8)]
    ctx = make_ctx(maparr_show(), episodes)
    claimed = make_claimed([1005, 1006])
    assets = AssetBundle(transcript=transcript)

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
                        "evidence_quotes": ["line 3"],
                    }
                ],
                "none_of_these": False,
            }
        )
    )

    plugin = TranscriptLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "ok"
    assert len(result.candidates) == 1
    candidate = result.candidates[0]
    assert candidate.ident.episode_ids == [1005, 1006]
    assert candidate.confidence == 0.7


@respx.mock
async def test_cross_season_multi_ref_candidate_survives_intact():
    # A whole-series roster lets the model return refs spanning two
    # seasons. Under contract v1 that candidate was dropped: CandidateIdent
    # carried one season, so [S1E10, S2E01] would have collapsed into a
    # real-but-wrong S1E01. Contract v2's ids have no season to collapse,
    # so the span now travels through exactly as the model meant it.
    transcript = make_transcript([f"line {i}" for i in range(25)])
    episodes = [maparr_episode(1 * 1000 + n, 1, n) for n in range(1, 11)] + [maparr_episode(2 * 1000 + 1, 2, 1)]
    ctx = make_ctx(maparr_show(), episodes)
    claimed = make_claimed([1010])
    assets = AssetBundle(transcript=transcript)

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
                        "evidence_quotes": ["line 3"],
                    }
                ],
                "none_of_these": False,
            }
        )
    )

    plugin = TranscriptLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "ok"
    [candidate] = [c for c in result.candidates if len(c.ident.episode_ids) == 2]
    assert candidate.ident.episode_ids == [1010, 2001]
    assert candidate.confidence == 0.7


@respx.mock
async def test_cross_season_multi_ref_does_not_disturb_other_candidates():
    # Same span, alongside a single-ref candidate: both become real
    # Candidates, keyed by their own id sets. The single-ref one covers the
    # claimed episode, so no derived dispute is appended.
    transcript = make_transcript([f"line {i}" for i in range(25)])
    episodes = [maparr_episode(1 * 1000 + n, 1, n) for n in range(1, 11)] + [maparr_episode(2 * 1000 + 1, 2, 1)]
    ctx = make_ctx(maparr_show(), episodes)
    claimed = make_claimed([1010])
    assets = AssetBundle(transcript=transcript)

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
                        "evidence_quotes": ["line 3"],
                    },
                    make_candidate(["e1010"], 0.6, season=1, episode=10, quotes=["line 3"]),
                ],
                "none_of_these": False,
            }
        )
    )

    plugin = TranscriptLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "ok"
    assert [c.ident.episode_ids for c in result.candidates] == [[1010, 2001], [1010]]
    assert [c.confidence for c in result.candidates] == [0.9, 0.6]


@respx.mock
async def test_derived_dispute_anchors_on_max_confidence_not_rank_order():
    # Rank order is unverified model self-report; the derived dispute must
    # anchor on the actual highest confidence among usable candidates, not
    # whichever one happened to be listed first.
    transcript = make_transcript([f"line {i}" for i in range(25)])
    episodes = [maparr_episode(1 * 1000 + n, 1, n) for n in range(1, 8)]
    ctx = make_ctx(maparr_show(), episodes)
    claimed = make_claimed([1005])
    assets = AssetBundle(transcript=transcript)

    respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=llm_response(
            {
                "candidates": [
                    make_candidate(["e1007"], 0.4, season=1, episode=7, quotes=["line 3"]),
                    make_candidate(["e1003"], 0.9, season=1, episode=3, quotes=["line 3"]),
                ],
                "none_of_these": False,
            }
        )
    )

    plugin = TranscriptLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "ok"
    by_episodes = {tuple(c.ident.episode_ids): c for c in result.candidates}
    assert set(by_episodes) == {(1007,), (1003,), (1005,)}
    assert by_episodes[(1005,)].confidence == pytest.approx(0.1)
    assert by_episodes[(1005,)].evidence["top_confidence"] == 0.9


@respx.mock
async def test_declared_numbers_recorded_not_penalized():
    transcript = make_transcript([f"line {i}" for i in range(25)])
    episodes = [maparr_episode(1 * 1000 + n, 1, n) for n in range(1, 8)]
    ctx = make_ctx(maparr_show(), episodes)
    claimed = make_claimed([1005])
    assets = AssetBundle(transcript=transcript)

    # Model picks the right ref (e1005) but declares the wrong number for it.
    respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=llm_response(
            {"candidates": [make_candidate(["e1005"], 0.9, season=1, episode=4, quotes=["line 3"])],
             "none_of_these": False}
        )
    )

    plugin = TranscriptLlmPlugin(make_config())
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
async def test_empty_candidates_none_of_these_true_abstains():
    transcript = make_transcript([f"line {i}" for i in range(25)])
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 5, 1, 5)])
    claimed = make_claimed([1005])
    assets = AssetBundle(transcript=transcript)

    respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=llm_response({"candidates": [], "none_of_these": True})
    )

    plugin = TranscriptLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "abstain"
    assert result.reason == "LLM: none of these episodes"


@respx.mock
async def test_empty_candidates_without_none_of_these_abstains():
    transcript = make_transcript([f"line {i}" for i in range(25)])
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 5, 1, 5)])
    claimed = make_claimed([1005])
    assets = AssetBundle(transcript=transcript)

    respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=llm_response({"candidates": [], "none_of_these": False})
    )

    plugin = TranscriptLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "abstain"
    assert result.reason == "LLM returned no candidates"


@respx.mock
async def test_malformed_json_then_retry_succeeds():
    transcript = make_transcript([f"line {i}" for i in range(25)])
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 5, 1, 5)])
    claimed = make_claimed([1005])
    assets = AssetBundle(transcript=transcript)

    bad_response = httpx.Response(200, json={"choices": [{"message": {"content": "not json"}}]})
    good_response = llm_response(
        {"candidates": [make_candidate(["e1005"], 0.7, season=1, episode=5, quotes=["line 3"])],
         "none_of_these": False}
    )
    route = respx.post(f"{BASE_URL}/chat/completions").mock(
        side_effect=[bad_response, good_response]
    )

    plugin = TranscriptLlmPlugin(make_config())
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
async def test_malformed_json_twice_returns_error():
    transcript = make_transcript([f"line {i}" for i in range(25)])
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 5, 1, 5)])
    claimed = make_claimed([1005])
    assets = AssetBundle(transcript=transcript)

    bad_response = httpx.Response(200, json={"choices": [{"message": {"content": "not json"}}]})
    route = respx.post(f"{BASE_URL}/chat/completions").mock(
        side_effect=[bad_response, bad_response]
    )

    plugin = TranscriptLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "error"
    assert result.reason
    assert route.call_count == 2


async def test_abstain_when_no_transcript():
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 1, 1, 1)])
    claimed = make_claimed([1001])
    assets = AssetBundle(transcript=None)

    plugin = TranscriptLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "abstain"
    assert result.reason == "no transcript"


async def test_abstain_when_too_few_segments():
    transcript = make_transcript(["one", "two", "three"])
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 1, 1, 1)])
    claimed = make_claimed([1001])
    assets = AssetBundle(transcript=transcript)

    plugin = TranscriptLlmPlugin(make_config(min_segments=20))
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "abstain"
    assert result.reason == "transcript too short"


async def test_abstain_when_no_llm_configured():
    transcript = make_transcript([f"line {i}" for i in range(25)])
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 1, 1, 1)])
    claimed = make_claimed([1001])
    assets = AssetBundle(transcript=transcript)

    plugin = TranscriptLlmPlugin(TranscriptLlmConfig())  # default base_url, no api_key
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "abstain"
    assert result.reason == "no LLM configured"


@respx.mock
async def test_prompt_contains_whole_series_titles_synopses_and_asr_disclaimer():
    # Roster is whole-series, not scoped to the claimed season -- season 2
    # titles must appear even though the file is claimed as S01E02. The
    # evidence text (user message) carries the ASR disclaimer ahead of the
    # transcript, since a whisper transcript is noisier than real subtitles.
    transcript = make_transcript([f"line {i}" for i in range(25)])
    episodes = [maparr_episode(1 * 1000 + n, 1, n, title=f"Title {n}", synopsis=f"Synopsis {n}") for n in range(1, 4)]
    episodes += [maparr_episode(2 * 1000 + 1, 2, 1, title="Season 2 Opener", synopsis="A new season begins.")]
    ctx = make_ctx(maparr_show(), episodes)
    claimed = make_claimed([1002])
    assets = AssetBundle(transcript=transcript)

    route = respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=llm_response(
            {"candidates": [make_candidate(["e1002"], 0.5, season=1, episode=2, quotes=["line 3"])],
             "none_of_these": False}
        )
    )

    plugin = TranscriptLlmPlugin(make_config())
    await plugin.identify(claimed, assets, ctx)

    body = json.loads(route.calls[0].request.content)
    assert body["messages"][0]["role"] == "system"
    system_prompt = body["messages"][0]["content"]
    assert body["messages"][1]["role"] == "user"
    user_prompt = body["messages"][1]["content"]
    assert "Title 1" in system_prompt
    assert "Synopsis 1" in system_prompt
    assert "Title 2" in system_prompt
    assert "Title 3" in system_prompt
    assert "Season 2 Opener" in system_prompt
    assert "automatic speech recognition" in user_prompt.lower()
    assert "line 0" in user_prompt


async def _sent_segments(lines, **cfg):
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 1, 1, 1)])
    route = respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=llm_response(
            {"candidates": [make_candidate(["e1001"], 0.5, season=1, episode=1, quotes=["line 3"])],
             "none_of_these": False}
        )
    )
    plugin = TranscriptLlmPlugin(make_config(**cfg))
    result = await plugin.identify(
        make_claimed([1001]), AssetBundle(transcript=make_transcript(lines)), ctx
    )
    user_prompt = json.loads(route.calls[0].request.content)["messages"][1]["content"]
    return result, user_prompt


@respx.mock
async def test_whole_transcript_sent_under_budget():
    result, user_prompt = await _sent_segments([f"segment number {i}" for i in range(150)])
    assert result.candidates[0].evidence["segment_count"] == 150
    assert result.candidates[0].evidence["segment_total"] == 150
    assert "segment number 0\n" in user_prompt and "segment number 149" in user_prompt
    assert "[...]" not in user_prompt


@respx.mock
async def test_over_budget_sends_four_spaced_blocks_not_the_head():
    result, user_prompt = await _sent_segments(
        [f"segment number {i}" for i in range(1000)], max_segments=100
    )
    ev = result.candidates[0].evidence
    assert ev["segment_count"] == 100 and ev["segment_total"] == 1000
    assert user_prompt.count("\n[...]\n") == 3
    assert "segment number 0\n" in user_prompt and "segment number 999" in user_prompt
    assert "segment number 500\n" not in user_prompt  # gap between blocks 2 and 3


@respx.mock
async def test_response_format_is_strict_json_schema():
    transcript = make_transcript([f"line {i}" for i in range(25)])
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 5, 1, 5)])
    claimed = make_claimed([1005])
    assets = AssetBundle(transcript=transcript)

    route = respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=llm_response(
            {"candidates": [make_candidate(["e1005"], 0.5, season=1, episode=5, quotes=["line 3"])],
             "none_of_these": False}
        )
    )

    plugin = TranscriptLlmPlugin(make_config())
    await plugin.identify(claimed, assets, ctx)

    body = json.loads(route.calls[0].request.content)
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["strict"] is True


@respx.mock
async def test_http_500_returns_error():
    # A persistent 5xx (still 5xx after LlmClient's one built-in retry)
    # exhausts the single configured provider -> surfaces as an error.
    transcript = make_transcript([f"line {i}" for i in range(25)])
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 5, 1, 5)])
    claimed = make_claimed([1005])
    assets = AssetBundle(transcript=transcript)

    route = respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=httpx.Response(500, text="boom")
    )

    plugin = TranscriptLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "error"
    assert result.reason
    assert route.call_count == 2


@respx.mock
async def test_empty_choices_returns_error_not_raise():
    transcript = make_transcript([f"line {i}" for i in range(25)])
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 5, 1, 5)])
    claimed = make_claimed([1005])
    assets = AssetBundle(transcript=transcript)

    respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=httpx.Response(200, json={"choices": []})
    )

    plugin = TranscriptLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "error"
    assert result.reason


@respx.mock
async def test_unresolvable_ref_dropped_falls_back_to_derived_dispute():
    # identify_episode drops a candidate whose ref doesn't resolve; if that
    # leaves candidates empty, the plugin still abstains (no top candidate).
    transcript = make_transcript([f"line {i}" for i in range(25)])
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 5, 1, 5)])
    claimed = make_claimed([1005])
    assets = AssetBundle(transcript=transcript)

    respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=llm_response(
            {"candidates": [make_candidate(["e9999"], 0.9, season=1, episode=5, quotes=["line 3"])],
             "none_of_these": False}
        )
    )

    plugin = TranscriptLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "abstain"
    assert result.reason == "LLM returned no candidates"


@respx.mock
async def test_providers_list_takes_precedence_and_falls_through():
    # `providers` set -> base_url/model/api_key are ignored; the first
    # provider is unavailable (429) so the second one serves the request,
    # and its response-body model is recorded in evidence with the failed
    # attempt recorded in provenance.
    transcript = make_transcript([f"line {i}" for i in range(25)])
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 5, 1, 5)])
    claimed = make_claimed([1005])
    assets = AssetBundle(transcript=transcript)

    respx.post("https://primary.test/v1/chat/completions").mock(return_value=httpx.Response(429))
    respx.post("https://backup.test/v1/chat/completions").mock(
        return_value=llm_response(
            {"candidates": [make_candidate(["e1005"], 0.6, season=1, episode=5, quotes=["line 3"])],
             "none_of_these": False},
            model="model-2",
        )
    )

    config = make_config(
        providers=[
            LlmProvider(name="primary", base_url="https://primary.test/v1", model="model-1"),
            LlmProvider(name="backup", base_url="https://backup.test/v1", model="model-2"),
        ]
    )
    plugin = TranscriptLlmPlugin(config)
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "ok"
    candidate = result.candidates[0]
    assert candidate.evidence["model"] == "model-2"
    assert candidate.evidence["provider"] == "backup"
    assert candidate.evidence["attempts"] == [{"provider": "primary", "error": "primary: HTTP 429"}]


async def test_malformed_episode_dict_never_raises_out_of_identify():
    # build_episode_roster fails loudly (KeyError) on a Sonarr episode dict
    # missing a required key -- identify() must never raise regardless, so
    # the roster build has to happen inside the never-raises try/except.
    transcript = make_transcript([f"line {i}" for i in range(25)])
    ctx = make_ctx(maparr_show(), [{"id": 1005, "season_number": 1}])  # missing episode_number
    claimed = make_claimed([1005])
    assets = AssetBundle(transcript=transcript)

    plugin = TranscriptLlmPlugin(make_config())
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "error"
    assert result.reason


@respx.mock
async def test_omits_authorization_header_when_api_key_empty():
    transcript = make_transcript([f"line {i}" for i in range(25)])
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 5, 1, 5)])
    claimed = make_claimed([1005])
    assets = AssetBundle(transcript=transcript)

    route = respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=llm_response(
            {"candidates": [make_candidate(["e1005"], 0.5, season=1, episode=5, quotes=["line 3"])],
             "none_of_these": False}
        )
    )

    plugin = TranscriptLlmPlugin(make_config(api_key=""))
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "ok"
    assert "authorization" not in {h.lower() for h in route.calls[0].request.headers}


@respx.mock
async def test_synopsis_echo_quotes_discount_and_annotate_and_asr_disclaimer_is_not_evidence():
    ctx = make_ctx(maparr_show(), [maparr_episode(1000 + n, 1, n) for n in range(1, 8)])
    echo = "expect errors misheard words run-on or truncated sentences"  # only in the disclaimer
    pick = make_candidate(["e1003"], 0.9, season=1, episode=3, quotes=[echo])
    respx.post(f"{BASE_URL}/chat/completions").mock(
        return_value=llm_response({"candidates": [pick], "none_of_these": False})
    )
    assert make_config().unverified_quote_discount == 1.0  # record-only unless the operator opts in
    plugin = TranscriptLlmPlugin(make_config(unverified_quote_discount=0.5))
    result = await plugin.identify(
        make_claimed([1005]),
        AssetBundle(transcript=make_transcript([f"line {i}" for i in range(25)])),
        ctx,
    )
    asserted, derived = result.candidates
    assert asserted.confidence == 0.45 and asserted.evidence["unverified_quotes"] == [echo]
    assert derived.confidence == 0.55
