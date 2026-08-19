# Expert Rebuild Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Rebuild the LLM experts (`subs-llm`, `transcript-llm`) against the
NodeReport contract with the redesigned prompt/schema (normative:
`docs/BACKLOG.md` item 1, `docs/llm-identification.md`), bring
`whisper-subs` evidence up to contract, and run the American Dad S05
acceptance benchmark.

**Architecture:** Prompt construction and response schema move to a shared
helper in `impostarr/llm.py` (both LLM experts already import it); answers
are opaque refs mapped locally; numbers become a cross-check signal, never
the answer. No court-engine changes — Plan 1
(`docs/plans/2026-08-19-court-core.md`) must be merged first.

**Tech Stack:** Python 3.12, pydantic 2, OpenAI-compatible chat APIs with
`response_format: json_schema`.

**Conventions:** TDD; `uv run pytest -q` green at every commit; external
API behaviour verified live, not assumed from docs (`docs/integrations.md`);
branch `feat/expert-rebuild` off `main`.

---

### Task 1: Episode-list prompt builder with synopses and opaque refs

**Files:**
- Modify: `src/impostarr/llm.py`
- Test: `tests/test_llm_prompt.py`

`build_episode_roster(episodes) -> Roster`: assigns each episode an opaque
ref (`e<episode_id>` is fine — the point is the model never sees it as
season/episode), renders title + synopsis lines, holds the ref→episode-id
map for local resolution. Behaviours (each a test):

- Roster covers the **whole series**, never scoped to the claimed season.
- Synopses included when present; missing synopsis renders title-only (do
  not drop the episode).
- Ref resolution round-trips; unknown ref → `None`, never a guess.
- Refs are returned bracket-tolerant (`"[e688]"` → `e688` — observed under
  `json_object`).

- [x] Failing tests → implement → green → commit `feat(llm): episode roster with opaque refs and synopses`.

### Task 2: Response schema and request contract

**Files:**
- Modify: `src/impostarr/llm.py`
- Test: `tests/test_llm_schema.py`

JSON schema (sent as `response_format: {type: "json_schema", strict: true}`
where the provider supports it; `json_object` fallback otherwise):

- `candidates`: ranked list, may be empty, each
  `{ref, confidence, season, episode, numbering_convention,
  evidence_quotes: [string]}`
- `none_of_these: bool`
- Confidence rubric with explicit anchors embedded in the system prompt
  (reuse the anchor wording agreed in `docs/BACKLOG.md` item 1; generic /
  formulaic dialogue must score low across all candidates rather than
  forcing a pick).

Behaviours (each a test, provider mocked at the HTTP client boundary —
live verification happens in Task 5):

- The declared season/episode is **never** used to resolve the episode; the
  ref is authoritative.
- Ref-vs-number disagreement sets a `numbering_disagreement` evidence flag
  and applies a confidence penalty (single multiplicative constant, named
  in config with a docstring); it never overrides the ref.
- `evidence_quotes` land in the candidate's evidence payload verbatim.
- Provenance: `model` read from the **response body**; `attempts` list
  (provider, error) accumulated across failover.

- [x] Failing tests → implement → green → commit `feat(llm): strict response schema, ref-authoritative resolution, provenance`.

### Task 3: Rebuild `subs-llm` on the new helpers

**Files:**
- Modify: `src/impostarr_expert_subs_llm/` (prompt assembly, candidate construction)
- Test: existing `tests/test_subs_llm*.py` — rewrite expectations, keep the plugin-contract tests

Behaviours:

- Candidates built from refs via the roster; multi-candidate ranked output
  preserved; empty list / `none_of_these` → the plugin's existing
  no-candidate handling (derived claimed dispute only after a successful
  response, as today — see `docs/scoring.md` "Evidence integrity").
- `identify()` still never raises; abstain/error taxonomy unchanged.
- Evidence carries `evidence_quotes`, `numbering_disagreement`, provenance.

- [x] Failing tests → implement → green → commit `feat(subs-llm): opaque-ref identification`.

### Task 4: Rebuild `transcript-llm` identically

**Files:**
- Modify: `src/impostarr_expert_transcript_llm/`
- Test: existing `tests/test_transcript_llm*.py`

Same behaviours as Task 3 over transcript input. Shared logic stays in
`impostarr/llm.py` — if Task 3 left anything copy-pasted, hoist it now.

- [x] Failing tests → implement → green → commit `feat(transcript-llm): opaque-ref identification`.

### Task 5: Live verification against real providers

Per repo rule: external-service behaviour is verified live, not from mocks.
Operator-run (needs API keys); record findings in `docs/integrations.md`.

- [x] Verify `json_schema` + `strict` acceptance per configured provider — live: OpenAI and Anthropic-compat both accept strict; no fallback needed (Ollama not deployed). See docs/integrations.md.
- [x] Run one real transcript through the engine (job 24); refs resolve, quotes verbatim, provenance model from body. Found + fixed: null-numbering muting; found: retired failover model alias (operator config).
- [x] Commit doc updates: `docs: record live json_schema/provider behaviour`.

### Task 6: `whisper-subs` contract conformance

**Files:**
- Modify: `src/impostarr_expert_whisper_subs/`
- Test: existing `tests/test_whisper_subs*.py`

No identification logic changes. Evidence payload gains the fields the
inspect panel's tree renders (similarity scores per compared episode,
refsub source/language). The abstain-on-missing-claimed-refsub behaviour
(commit `a194f17`) must be preserved by an explicit regression test if one
does not already exist.

- [x] Failing/regression tests → implement → green → commit `feat(whisper-subs): contract-complete evidence`.

### Task 7: American Dad S05 acceptance benchmark

Operator-run against the live deployment (see `docs/local-deployment.md`),
after merge. This is the spec's acceptance gate.

- [ ] Re-run the season (rerun action on the 20 jobs, or backfill with cleared plugin cache — reruns append superseding rows, so before/after is queryable).
- [ ] Acceptance: a correctly-labelled season comes back overwhelmingly `matched` (target: ≥18/20, vs 3/20 before); every non-matched job's evidence tree names a human-checkable reason.
- [ ] Record results in `docs/llm-identification.md` (append a "post-redesign benchmark" section with the numbers).

### Task 8: Close-out

- [ ] Full suite + `cd web && npm test` green; `docs/BACKLOG.md` item 1 marked done (delete the item, per backlog discipline — the spec and `docs/llm-identification.md` carry the rationale).
- [ ] Merge `feat/expert-rebuild` → `main` with `Merge feat/expert-rebuild: opaque-ref LLM identification + benchmark`.
