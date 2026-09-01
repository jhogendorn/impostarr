from __future__ import annotations

import json

import httpx
import respx

from impostarr.llm import (
    LlmClient,
    LlmProvider,
    build_episode_roster,
    build_response_format,
    clamp01,
    identify_episode,
)
from impostarr.numbering import EpisodeNumbering

PROVIDER_A = LlmProvider(name="a", base_url="https://a.test/v1", model="model-a", api_key="key-a")
PROVIDER_B = LlmProvider(name="b", base_url="https://b.test/v1", model="model-b", api_key="key-b")

EPISODES = [
    {"id": 101, "season_number": 1, "episode_number": 1, "title": "Pilot", "overview": "It begins."},
    {"id": 102, "season_number": 1, "episode_number": 2, "title": "Second", "overview": "More stuff."},
    {
        "id": 688,
        "season_number": 5,
        "episode_number": 17,
        "title": "Every Which Way But Lose",
        "overview": "Football dialogue.",
    },
]


def _ok(body: dict, *, model: str = "actual-response-model") -> httpx.Response:
    return httpx.Response(
        200,
        json={"model": model, "choices": [{"message": {"content": json.dumps(body)}}]},
    )


def _client(providers: list[LlmProvider]) -> LlmClient:
    return LlmClient(providers, http=httpx.AsyncClient())


def test_clamp01_is_public():
    assert clamp01(-1.0) == 0.0
    assert clamp01(2.0) == 1.0
    assert clamp01(0.5) == 0.5


def _walk(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)


def test_response_format_is_strict_legal():
    # OpenAI's documented strict-mode constraints: `minItems`/`maxItems`
    # (and other array-bounds keywords) are UNSUPPORTED -- a schema
    # carrying one would 400 on every real strict request. The runtime
    # empty-refs guard in identify_episode enforces "at least one ref"
    # instead. season/episode must be nullable (declared null for
    # multi-ref candidates) via the strict-mode null-union idiom, while
    # staying in `required` (strict mode requires every property).
    response_format = build_response_format()

    assert response_format["type"] == "json_schema"
    assert response_format["json_schema"]["strict"] is True

    schema = response_format["json_schema"]["schema"]
    for node in _walk(schema):
        assert "minItems" not in node
        assert "maxItems" not in node

    candidate_schema = schema["properties"]["candidates"]["items"]
    assert candidate_schema["properties"]["season"]["type"] == ["integer", "null"]
    assert candidate_schema["properties"]["episode"]["type"] == ["integer", "null"]
    assert "season" in candidate_schema["required"]
    assert "episode" in candidate_schema["required"]


@respx.mock
async def test_declared_numbering_never_used_to_resolve_episode():
    # The model picks ref e688 (the correct episode) but declares a
    # season/episode that matches a DIFFERENT roster entry (e101's real
    # numbering). Resolution must follow the ref, never the declared number.
    respx.post(f"{PROVIDER_A.base_url}/chat/completions").mock(
        return_value=_ok(
            {
                "candidates": [
                    {
                        "refs": ["e688"],
                        "confidence": 0.9,
                        "season": 1,
                        "episode": 1,
                        "numbering_convention": "aired",
                        "evidence_quotes": ["some quote"],
                    }
                ],
                "none_of_these": False,
            }
        )
    )
    roster = build_episode_roster(EPISODES)
    client = _client([PROVIDER_A])

    result = await identify_episode(client, roster, "Test Show", "some transcript text")

    assert len(result.candidates) == 1
    assert result.candidates[0].episode_ids == [688]
    assert result.candidates[0].episode_ids != [101]


@respx.mock
async def test_declared_numbers_recorded_never_compared_or_penalized():
    # e688's real numbering is (5, 17); the model declares (5, 3). The
    # declaration is a "declared"-source number (impostarr.numbering):
    # recorded verbatim, never compared against tvdb, never a confidence
    # input -- the old 0.8x penalty fired on correct picks throughout the
    # ground-truth season (docs/american-dad-s05-ground-truth.md).
    respx.post(f"{PROVIDER_A.base_url}/chat/completions").mock(
        return_value=_ok(
            {
                "candidates": [
                    {
                        "refs": ["e688"],
                        "confidence": 0.9,
                        "season": 5,
                        "episode": 3,
                        "numbering_convention": "aired",
                        "evidence_quotes": [],
                    }
                ],
                "none_of_these": False,
            }
        )
    )
    roster = build_episode_roster(EPISODES)
    client = _client([PROVIDER_A])

    result = await identify_episode(client, roster, "Test Show", "some transcript text")

    candidate = result.candidates[0]
    assert candidate.episode_ids == [688]
    assert candidate.numbering == EpisodeNumbering(season=5, episode=17, source="tvdb")
    assert candidate.confidence == 0.9
    assert candidate.evidence["declared"] == {
        "season": 5,
        "episode": 3,
        "source": "declared",
        "convention_per_model": "aired",
    }
    assert candidate.evidence["ref_numbering"] == {
        "season": 5,
        "episode": 17,
        "source": "tvdb",
    }


@respx.mock
async def test_matching_declared_numbers_also_just_recorded():
    # e688's real numbering IS (5, 17) -- declared numbering agrees, so no
    # penalty and the flag is False.
    respx.post(f"{PROVIDER_A.base_url}/chat/completions").mock(
        return_value=_ok(
            {
                "candidates": [
                    {
                        "refs": ["e688"],
                        "confidence": 0.9,
                        "season": 5,
                        "episode": 17,
                        "numbering_convention": "aired",
                        "evidence_quotes": [],
                    }
                ],
                "none_of_these": False,
            }
        )
    )
    roster = build_episode_roster(EPISODES)
    client = _client([PROVIDER_A])

    result = await identify_episode(client, roster, "Test Show", "some transcript text")

    candidate = result.candidates[0]
    assert candidate.numbering == EpisodeNumbering(season=5, episode=17, source="tvdb")
    assert candidate.evidence["declared"]["season"] == 5
    assert candidate.evidence["declared"]["episode"] == 17
    assert candidate.confidence == 0.9


@respx.mock
async def test_null_declared_numbering_on_single_ref_candidate_records_none():
    # A single-ref candidate that declares season/episode as null (the
    # model is allowed to abstain from the cross-check) must not be
    # penalized or flagged -- the both-fields-present gate exempts it.
    respx.post(f"{PROVIDER_A.base_url}/chat/completions").mock(
        return_value=_ok(
            {
                "candidates": [
                    {
                        "refs": ["e688"],
                        "confidence": 0.7,
                        "season": None,
                        "episode": None,
                        "numbering_convention": "aired",
                        "evidence_quotes": [],
                    }
                ],
                "none_of_these": False,
            }
        )
    )
    roster = build_episode_roster(EPISODES)
    client = _client([PROVIDER_A])

    result = await identify_episode(client, roster, "Test Show", "some transcript text")

    candidate = result.candidates[0]
    assert candidate.episode_ids == [688]
    # numbering is the roster's own fact about the ref, carried even when the
    # model declines to declare numbers (live finding: models send nulls) --
    # only the penalty/flag depend on an actual declared disagreement.
    assert candidate.numbering == EpisodeNumbering(season=5, episode=17, source="tvdb")
    assert candidate.evidence["declared"] is None
    assert candidate.confidence == 0.7


@respx.mock
async def test_multi_ref_candidate_with_null_numbering_parses_cleanly():
    respx.post(f"{PROVIDER_A.base_url}/chat/completions").mock(
        return_value=_ok(
            {
                "candidates": [
                    {
                        "refs": ["e101", "e102"],
                        "confidence": 0.8,
                        "season": None,
                        "episode": None,
                        "numbering_convention": "aired",
                        "evidence_quotes": [],
                    }
                ],
                "none_of_these": False,
            }
        )
    )
    roster = build_episode_roster(EPISODES)
    client = _client([PROVIDER_A])

    result = await identify_episode(client, roster, "Test Show", "some transcript text")

    candidate = result.candidates[0]
    assert candidate.episode_ids == [101, 102]
    assert candidate.numbering is None
    assert candidate.evidence["ref_numbering"] is None
    assert candidate.confidence == 0.8


@respx.mock
async def test_multi_ref_candidate_resolves_to_both_episode_ids():
    # A file spanning two episodes (e.g. S05E20-E21): the model returns a
    # single candidate naming both refs.
    respx.post(f"{PROVIDER_A.base_url}/chat/completions").mock(
        return_value=_ok(
            {
                "candidates": [
                    {
                        "refs": ["e101", "e102"],
                        "confidence": 0.8,
                        "season": 1,
                        "episode": 1,
                        "numbering_convention": "aired",
                        "evidence_quotes": ["spans two episodes"],
                    }
                ],
                "none_of_these": False,
            }
        )
    )
    roster = build_episode_roster(EPISODES)
    client = _client([PROVIDER_A])

    result = await identify_episode(client, roster, "Test Show", "some transcript text")

    assert len(result.candidates) == 1
    candidate = result.candidates[0]
    assert candidate.episode_ids == [101, 102]
    assert candidate.refs == ["e101", "e102"]
    # The numbering cross-check doesn't apply to multi-ref candidates -- a
    # single declared season/episode can't describe a span -- so no penalty
    # is applied even though a season/episode was declared.
    assert candidate.numbering is None
    assert candidate.evidence["ref_numbering"] is None
    assert candidate.confidence == 0.8


@respx.mock
async def test_multi_ref_candidate_with_any_unresolvable_ref_is_dropped_whole():
    # Partial resolution would fabricate a different span than what the
    # model actually meant -- the whole candidate is dropped instead.
    respx.post(f"{PROVIDER_A.base_url}/chat/completions").mock(
        return_value=_ok(
            {
                "candidates": [
                    {
                        "refs": ["e101", "e999999"],
                        "confidence": 0.8,
                        "season": 1,
                        "episode": 1,
                        "numbering_convention": "aired",
                        "evidence_quotes": [],
                    }
                ],
                "none_of_these": False,
            }
        )
    )
    roster = build_episode_roster(EPISODES)
    client = _client([PROVIDER_A])

    result = await identify_episode(client, roster, "Test Show", "some transcript text")

    assert result.candidates == []


@respx.mock
async def test_evidence_quotes_land_verbatim():
    quotes = ["exact line one", "exact line two -- unchanged"]
    respx.post(f"{PROVIDER_A.base_url}/chat/completions").mock(
        return_value=_ok(
            {
                "candidates": [
                    {
                        "refs": ["e688"],
                        "confidence": 0.5,
                        "season": 5,
                        "episode": 17,
                        "numbering_convention": "aired",
                        "evidence_quotes": quotes,
                    }
                ],
                "none_of_these": False,
            }
        )
    )
    roster = build_episode_roster(EPISODES)
    client = _client([PROVIDER_A])

    result = await identify_episode(client, roster, "Test Show", "some transcript text")

    assert result.candidates[0].evidence["evidence_quotes"] == quotes


@respx.mock
async def test_model_read_from_response_body_not_config():
    # PROVIDER_A.model is "model-a" (config); the response body says the
    # actual serving model was something else -- provenance must reflect
    # the body, which matters under failover where the configured name and
    # the model that actually answered can diverge.
    respx.post(f"{PROVIDER_A.base_url}/chat/completions").mock(
        return_value=_ok(
            {"candidates": [], "none_of_these": True},
            model="gpt-4o-mini-2024-07-18",
        )
    )
    roster = build_episode_roster(EPISODES)
    client = _client([PROVIDER_A])

    result = await identify_episode(client, roster, "Test Show", "some transcript text")

    assert result.model == "gpt-4o-mini-2024-07-18"
    assert result.model != PROVIDER_A.model


@respx.mock
async def test_attempts_accumulated_across_failover():
    respx.post(f"{PROVIDER_A.base_url}/chat/completions").mock(return_value=httpx.Response(401))
    respx.post(f"{PROVIDER_B.base_url}/chat/completions").mock(
        return_value=_ok({"candidates": [], "none_of_these": True}, model="model-b-served")
    )
    roster = build_episode_roster(EPISODES)
    client = _client([PROVIDER_A, PROVIDER_B])

    result = await identify_episode(client, roster, "Test Show", "some transcript text")

    assert len(result.attempts) == 1
    assert result.attempts[0].provider == "a"
    assert result.attempts[0].error
    assert result.model == "model-b-served"


@respx.mock
async def test_provider_name_of_serving_provider_is_recorded():
    # `model` alone can't disambiguate configured providers that happen to
    # serve the same model string -- `provider` carries the configured
    # LlmProvider.name that actually answered, not the one(s) that fell
    # through.
    respx.post(f"{PROVIDER_A.base_url}/chat/completions").mock(return_value=httpx.Response(401))
    respx.post(f"{PROVIDER_B.base_url}/chat/completions").mock(
        return_value=_ok({"candidates": [], "none_of_these": True}, model="model-b-served")
    )
    roster = build_episode_roster(EPISODES)
    client = _client([PROVIDER_A, PROVIDER_B])

    result = await identify_episode(client, roster, "Test Show", "some transcript text")

    assert result.provider == "b"


@respx.mock
async def test_empty_candidates_is_a_first_class_outcome():
    respx.post(f"{PROVIDER_A.base_url}/chat/completions").mock(
        return_value=_ok({"candidates": [], "none_of_these": False})
    )
    roster = build_episode_roster(EPISODES)
    client = _client([PROVIDER_A])

    result = await identify_episode(client, roster, "Test Show", "some transcript text")

    assert result.candidates == []
    assert result.none_of_these is False


@respx.mock
async def test_none_of_these_is_a_first_class_outcome():
    respx.post(f"{PROVIDER_A.base_url}/chat/completions").mock(
        return_value=_ok({"candidates": [], "none_of_these": True})
    )
    roster = build_episode_roster(EPISODES)
    client = _client([PROVIDER_A])

    result = await identify_episode(client, roster, "Test Show", "some transcript text")

    assert result.candidates == []
    assert result.none_of_these is True


@respx.mock
async def test_unresolvable_ref_is_dropped_not_guessed():
    # A ref that doesn't match anything we issued must never resolve to a
    # guessed episode id -- Roster.resolve returns None, and identify_episode
    # must not fabricate a candidate for it.
    respx.post(f"{PROVIDER_A.base_url}/chat/completions").mock(
        return_value=_ok(
            {
                "candidates": [
                    {
                        "refs": ["e999999"],
                        "confidence": 0.9,
                        "season": 1,
                        "episode": 1,
                        "numbering_convention": "aired",
                        "evidence_quotes": [],
                    }
                ],
                "none_of_these": False,
            }
        )
    )
    roster = build_episode_roster(EPISODES)
    client = _client([PROVIDER_A])

    result = await identify_episode(client, roster, "Test Show", "some transcript text")

    assert result.candidates == []


@respx.mock
async def test_non_dict_candidate_entry_is_skipped_not_raised():
    respx.post(f"{PROVIDER_A.base_url}/chat/completions").mock(
        return_value=_ok(
            {
                "candidates": [
                    "not a dict",
                    {
                        "refs": ["e688"],
                        "confidence": 0.7,
                        "season": 5,
                        "episode": 17,
                        "numbering_convention": "aired",
                        "evidence_quotes": [],
                    },
                ],
                "none_of_these": False,
            }
        )
    )
    roster = build_episode_roster(EPISODES)
    client = _client([PROVIDER_A])

    result = await identify_episode(client, roster, "Test Show", "some transcript text")

    # The malformed entry is dropped; the good one right after it survives.
    assert len(result.candidates) == 1
    assert result.candidates[0].episode_ids == [688]


@respx.mock
async def test_non_coercible_confidence_is_skipped_not_raised():
    respx.post(f"{PROVIDER_A.base_url}/chat/completions").mock(
        return_value=_ok(
            {
                "candidates": [
                    {
                        "refs": ["e101"],
                        "confidence": "very confident",
                        "season": 1,
                        "episode": 1,
                        "numbering_convention": "aired",
                        "evidence_quotes": [],
                    },
                    {
                        "refs": ["e688"],
                        "confidence": 0.6,
                        "season": 5,
                        "episode": 17,
                        "numbering_convention": "aired",
                        "evidence_quotes": [],
                    },
                ],
                "none_of_these": False,
            }
        )
    )
    roster = build_episode_roster(EPISODES)
    client = _client([PROVIDER_A])

    result = await identify_episode(client, roster, "Test Show", "some transcript text")

    # One malformed entry doesn't discard the good response.
    assert len(result.candidates) == 1
    assert result.candidates[0].episode_ids == [688]
