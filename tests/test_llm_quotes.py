from __future__ import annotations

from impostarr.llm import IdentifiedCandidate, verify_quotes

TEXT = (
    "I told you, Stan, the CIA doesn't do weddings.\n"
    "Roger, put the alien costume down. Hayley is going to be so mad when she finds out "
    "about the hamster funeral.\n[...]\nKlaus, stop talking to the goldfish."
)
NEAR = "Hailey is going to be so mad when she finds out about the hamster funeral"  # ASR variant
SYNOPSIS = "Stan becomes convinced his neighbour is a Russian spy and enlists Roger to investigate"
EXACT = "Roger, put the alien costume down."


def cand(quotes, confidence=0.9, ids=(1,)):
    return IdentifiedCandidate(
        episode_ids=list(ids), refs=[f"e{i}" for i in ids], confidence=confidence,
        evidence={"evidence_quotes": quotes, "declared": None},
    )


def run(quotes, discount=0.5):
    (out,) = verify_quotes([cand(quotes)], TEXT, discount)
    return out


def test_verified_quotes_leave_confidence_alone():
    out = run([EXACT, NEAR])  # exact (punctuation differs) and a near match
    assert out.confidence == 0.9
    assert "unverified_quotes" not in out.evidence


def test_synopsis_echo_is_discounted_and_annotated():
    out = run([SYNOPSIS])
    assert out.confidence == 0.45
    assert out.evidence["unverified_quotes"] == [SYNOPSIS]
    assert out.evidence["evidence_quotes"] == [SYNOPSIS]


def test_exactly_half_verified_is_not_discounted_but_annotated():
    out = run([EXACT, SYNOPSIS])
    assert out.confidence == 0.9
    assert out.evidence["unverified_quotes"] == [SYNOPSIS]


def test_fewer_than_half_verified_is_discounted():
    out = run([EXACT, SYNOPSIS, SYNOPSIS + " again"])
    assert out.confidence == 0.45
    assert len(out.evidence["unverified_quotes"]) == 2


def test_no_quotes_is_untouched():
    out = run([])
    assert out.confidence == 0.9
    assert "unverified_quotes" not in out.evidence


def test_discount_of_one_disables_discount_but_keeps_annotation():
    out = run([SYNOPSIS], discount=1.0)
    assert out.confidence == 0.9
    assert out.evidence["unverified_quotes"] == [SYNOPSIS]


def test_short_quote_needs_an_exact_substring():
    assert run(["alien costume"]).confidence == 0.9  # 13 chars, exact
    assert run(["goldfish"]).confidence == 0.9  # < 12 chars but exact substring
    assert run(["goldfisch"]).confidence == 0.45  # < 12 chars, near miss does not count
    assert run(["..."]).confidence == 0.45  # nothing left after normalising


def test_threshold_separates_real_near_match_from_synopsis_style():
    from impostarr.llm.identify import _normalise, _quote_verified

    text = _normalise(TEXT)
    assert _quote_verified(NEAR, text)
    assert not _quote_verified(SYNOPSIS, text)
    assert not _quote_verified("Francine and Hayley take a road trip to the Langley wedding", text)
