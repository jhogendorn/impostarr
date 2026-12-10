from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from impostarr.plugins.base import AssetBundle, CandidateScope
from impostarr_expert_claim_verifier.plugin import (
    CRIT,
    INSTR,
    ClaimVerifierConfig,
    ClaimVerifierPlugin,
    sample_transcript,
)

from .conftest import make_claimed, make_ctx, maparr_episode, maparr_show

URL = "http://decision-model.test/v1/systemone"


def episodes() -> list[dict[str, Any]]:
    return [
        maparr_episode(10, 1, 1),
        maparr_episode(11, 1, 2),
        maparr_episode(12, 1, 3),
        maparr_episode(13, 1, 4),
        maparr_episode(20, 2, 1),
    ]


def ctx(eps: list[dict[str, Any]] | None = None):
    return make_ctx(maparr_show(), episodes() if eps is None else eps)


def assets(n: int = 25) -> AssetBundle:
    return AssetBundle(
        transcript={"segments": [{"text": f" line {i} "} for i in range(n)], "language": "en"}
    )


class Server:
    def __init__(self, answers: dict[str, float] | None = None, **kw: Any) -> None:
        self.answers = answers or {}
        self.kw = kw
        self.bodies: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append(json.loads(request.content))
        if "error" in self.kw:
            raise self.kw["error"]
        if "response" in self.kw:
            return self.kw["response"]
        out = {"answers": {k: {"noul": v} for k, v in self.answers.items()}}
        if "model" in self.kw:
            out["model"] = self.kw["model"]
        return httpx.Response(200, json=out)


def plugin(server: Server, **cfg: Any) -> ClaimVerifierPlugin:
    cfg.setdefault("base_url", URL)
    http = httpx.AsyncClient(transport=httpx.MockTransport(server))
    return ClaimVerifierPlugin(ClaimVerifierConfig(**cfg), http=http)


async def run(p: ClaimVerifierPlugin, ids=(11,), a=None, c=None):
    return await p.identify(make_claimed(list(ids)), a or assets(), c or ctx())


ALL = {"e10": 0.02, "e11": 0.8, "e12": 0.04}


async def test_ok_with_claim_and_neighbours():
    server = Server(ALL, model="clef")
    result = await run(plugin(server))
    assert result.status == "ok"
    got = {c.ident.episode_ids[0]: c.confidence for c in result.candidates}
    assert got == {11: 0.8, 10: 0.02, 12: 0.04}
    assert result.candidates[0].ident.episode_ids == [11]
    assert result.candidates[0].ident.series == "claimed"
    assert result.candidates[0].evidence == {"p_yes": 0.8, "chars_sent": len(server.bodies[0]["state"]["transcript"]), "model": "clef"}


async def test_request_shape():
    server = Server(ALL)
    await run(plugin(server, model="m"))
    (body,) = server.bodies
    assert list(body) == ["model", "state", "questions"]
    assert body["model"] == "m"
    assert body["state"]["transcript"].startswith("line 0\nline 1")
    assert set(body["questions"]) == {"e10", "e11", "e12"}
    doc = episodes()[1]
    q = body["questions"]["e11"]
    assert q == {
        "type": "noul",
        "instructions": INSTR.format(title=doc["title"], overview=doc["synopsis"]),
        "criteria": CRIT,
    }
    assert list(q["criteria"]) == ["true", "false"]


async def test_evidence_model_defaults_to_config():
    result = await run(plugin(Server(ALL), model="cfg"))
    assert result.candidates[0].evidence["model"] == "cfg"


async def test_confidence_clamped():
    result = await run(plugin(Server({"e11": 1.3, "e10": -0.1}), neighbours=1))
    assert [c.confidence for c in result.candidates] == [1.0, 0.0]


@pytest.mark.parametrize(
    ("cfg", "a", "ids", "reason"),
    [
        ({"base_url": ""}, None, (11,), "no decision model configured"),
        ({}, AssetBundle(), (11,), "no transcript"),
        ({}, assets(5), (11,), "transcript too short"),
        ({}, None, (11, 12), "claim names more than one episode"),
        ({}, None, (999,), "claimed episode has no overview in the series data"),
    ],
)
async def test_abstains(cfg, a, ids, reason):
    server = Server(ALL)
    result = await run(plugin(server, **cfg), ids=ids, a=a)
    assert (result.status, result.reason, result.candidates) == ("abstain", reason, [])
    assert server.bodies == []


async def test_abstains_when_claimed_overview_empty():
    eps = episodes()
    eps[1]["synopsis"] = None
    result = await run(plugin(Server(ALL)), c=ctx(eps))
    assert result.status == "abstain"


@pytest.mark.parametrize(
    "server",
    [
        Server(response=httpx.Response(500, text="boom")),
        Server(error=httpx.ReadTimeout("slow")),
        Server(response=httpx.Response(200, text="not json")),
        Server(response=httpx.Response(200, json={"nope": 1})),
        Server({"e10": 0.1, "e12": 0.1}),  # no answer for the claim
    ],
)
async def test_failures_are_errors(server):
    result = await run(plugin(server))
    assert result.status == "error"
    assert result.reason
    assert result.candidates == []


async def test_missing_neighbour_answer_is_dropped():
    result = await run(plugin(Server({"e11": 0.7, "e12": 0.1})))
    assert [c.ident.episode_ids[0] for c in result.candidates] == [11, 12]


async def test_neighbours_skip_other_season_and_no_overview():
    eps = episodes()
    eps[3]["synopsis"] = ""  # 13 has no overview
    server = Server({"e11": 0.5})
    await run(plugin(server, neighbours=2), ids=(12,), c=ctx(eps))
    assert set(server.bodies[0]["questions"]) == {"e10", "e11", "e12"}
    server = Server({"e13": 0.5})
    await run(plugin(server, neighbours=1), ids=(13,), c=ctx(episodes()))
    assert set(server.bodies[0]["questions"]) == {"e12", "e13"}  # e20 is season 2


async def test_neighbours_zero_asks_only_the_claim():
    server = Server({"e11": 0.6})
    result = await run(plugin(server, neighbours=0))
    assert set(server.bodies[0]["questions"]) == {"e11"}
    assert len(result.candidates) == 1


async def test_malformed_document_does_not_raise():
    result = await run(plugin(Server(ALL)), c=ctx([{"id": 11}, {"synopsis": "x"}, {"id": None, "synopsis": 5}]))
    assert result.status in ("abstain", "error")


async def test_aclose_owned_and_injected():
    owned = ClaimVerifierPlugin(ClaimVerifierConfig(base_url=URL))
    await owned.aclose()
    assert owned._http.is_closed
    injected = plugin(Server())
    await injected.aclose()
    assert not injected._http.is_closed
    await injected._http.aclose()


def test_owned_client_gives_up_quickly_on_an_unreachable_host():
    owned = ClaimVerifierPlugin(ClaimVerifierConfig(base_url=URL, timeout_s=600))
    assert owned._http.timeout.connect == 10
    assert owned._http.timeout.read == 600


def test_sample_whole_when_short():
    assert sample_transcript("a" * 300, 300) == "a" * 300


def test_sample_three_slices_when_long():
    text = "".join(chr(65 + (i // 10) % 26) for i in range(10000))
    out = sample_transcript(text, 300)
    assert out == " ... ".join(text[o : o + 100] for o in (1500, 4500, 7500))


# -- under a scope: ask about the scoped candidates only -------------------


def scope(*entries) -> CandidateScope:
    return CandidateScope(candidates=tuple(frozenset(e) for e in entries))


async def scoped(server: Server, s: CandidateScope, ids=(11,), c=None, a=None, **cfg):
    return await plugin(server, **cfg).identify(
        make_claimed(list(ids)), a or assets(), c or ctx(), scope=s
    )


def test_accepts_scope():
    assert ClaimVerifierPlugin.accepts_scope is True


async def test_scope_asks_only_the_scoped_candidates_not_the_claim_or_neighbours():
    server = Server({"e20": 0.66, "e13": 0.1})
    result = await scoped(server, scope({20}, {13}), neighbours=1)

    (body,) = server.bodies
    assert list(body["questions"]) == ["e20", "e13"]
    doc = episodes()[4]
    assert body["questions"]["e20"] == {
        "type": "noul",
        "instructions": INSTR.format(title=doc["title"], overview=doc["synopsis"]),
        "criteria": CRIT,
    }
    assert result.status == "ok"
    got = [(c.ident.series, c.ident.episode_ids, c.confidence) for c in result.candidates]
    assert got == [("claimed", [20], 0.66), ("claimed", [13], 0.1)]


async def test_scope_skips_multi_episode_and_synopsis_less_entries():
    eps = episodes()
    eps[3]["synopsis"] = ""  # 13
    server = Server({"e12": 0.4})
    result = await scoped(server, scope({20, 10}, {13}, {12}, {999}), c=ctx(eps))

    assert list(server.bodies[0]["questions"]) == ["e12"]
    assert [c.ident.episode_ids for c in result.candidates] == [[12]]


async def test_scope_with_nothing_askable_abstains_without_a_request():
    server = Server({})
    result = await scoped(server, scope({20, 10}, {999}))

    assert result.status == "abstain"
    assert result.reason == "no scoped candidate is one episode with a synopsis"
    assert server.bodies == []


async def test_scope_ignores_a_double_episode_claim():
    """The claim is not asked about, so its episode count does not matter."""
    result = await scoped(Server({"e20": 0.7}), scope({20}), ids=(11, 12))
    assert result.status == "ok"


async def test_scope_still_needs_an_endpoint_and_a_transcript():
    no_url = await scoped(Server({}), scope({20}), base_url="")
    no_transcript = await scoped(Server({}), scope({20}), a=AssetBundle())
    assert (no_url.status, no_transcript.status) == ("abstain", "abstain")


async def test_scope_without_any_answer_is_an_error():
    result = await scoped(Server({"e99": 0.5}), scope({20}))
    assert result.status == "error"
