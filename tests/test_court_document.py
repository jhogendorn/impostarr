from __future__ import annotations

import pytest

from impostarr.dag.document import CourtDocumentError, parse_court_document

SPEC_EXAMPLE = """\
name: default

court:
  - judge: tier
    config: {satisfied_when: {claimed: 0.95}}
    hears:
      - judge: logodds
        label: free experts
        config: {reject_outliers: true}
        hears:
          - expert: whisper-subs
          - expert: subs-llm
            config: {provider: ollama, model: qwen2.5}
      - judge: logodds
        label: paid experts
        hears:
          - expert: subs-llm
            config: {provider: openai, model: gpt-4o-mini}
          - expert: transcript-llm
"""


def test_spec_example_parses():
    doc = parse_court_document(SPEC_EXAMPLE)

    assert doc.name == "default"

    root = doc.root
    assert root.node_path == "court[0]"
    assert root.kind == "judge"
    assert root.plugin == "tier"
    assert root.label is None
    assert root.config == {"satisfied_when": {"claimed": 0.95}}
    assert len(root.hears) == 2

    free = root.hears[0]
    assert free.node_path == "court[0].hears[0]"
    assert free.kind == "judge"
    assert free.plugin == "logodds"
    assert free.label == "free experts"
    assert free.config == {"reject_outliers": True}
    assert len(free.hears) == 2

    whisper = free.hears[0]
    assert whisper.node_path == "court[0].hears[0].hears[0]"
    assert whisper.kind == "expert"
    assert whisper.plugin == "whisper-subs"
    assert whisper.config == {}
    assert whisper.hears == []

    subs_llm_free = free.hears[1]
    assert subs_llm_free.node_path == "court[0].hears[0].hears[1]"
    assert subs_llm_free.plugin == "subs-llm"
    assert subs_llm_free.config == {"provider": "ollama", "model": "qwen2.5"}

    paid = root.hears[1]
    assert paid.node_path == "court[0].hears[1]"
    assert paid.label == "paid experts"
    assert len(paid.hears) == 2

    subs_llm_paid = paid.hears[0]
    assert subs_llm_paid.node_path == "court[0].hears[1].hears[0]"
    assert subs_llm_paid.config == {"provider": "openai", "model": "gpt-4o-mini"}

    transcript_llm = paid.hears[1]
    assert transcript_llm.node_path == "court[0].hears[1].hears[1]"
    assert transcript_llm.kind == "expert"
    assert transcript_llm.plugin == "transcript-llm"
    assert transcript_llm.config == {}


def test_two_roots_reject():
    text = """\
name: bad
court:
  - expert: whisper-subs
  - expert: subs-llm
"""
    with pytest.raises(CourtDocumentError, match=r"court"):
        parse_court_document(text)


def test_two_roots_error_suggests_wrapping_in_judge():
    text = """\
name: bad
court:
  - expert: whisper-subs
  - expert: subs-llm
"""
    with pytest.raises(CourtDocumentError, match=r"judge"):
        parse_court_document(text)


def test_zero_roots_reject():
    text = """\
name: bad
court: []
"""
    with pytest.raises(CourtDocumentError, match=r"court"):
        parse_court_document(text)


def test_expert_with_hears_rejects():
    text = """\
name: bad
court:
  - expert: whisper-subs
    hears:
      - expert: subs-llm
"""
    with pytest.raises(CourtDocumentError, match=r"court\[0\]"):
        parse_court_document(text)


def test_judge_without_hears_rejects():
    text = """\
name: bad
court:
  - judge: logodds
"""
    with pytest.raises(CourtDocumentError, match=r"court\[0\]"):
        parse_court_document(text)


def test_judge_with_empty_hears_rejects():
    text = """\
name: bad
court:
  - judge: logodds
    hears: []
"""
    with pytest.raises(CourtDocumentError, match=r"court\[0\]"):
        parse_court_document(text)


def test_judge_with_null_hears_rejects():
    text = """\
name: bad
court:
  - judge: logodds
    hears:
"""
    with pytest.raises(CourtDocumentError, match=r"court\[0\]"):
        parse_court_document(text)


def test_expert_with_empty_hears_list_rejects():
    text = """\
name: bad
court:
  - expert: whisper-subs
    hears: []
"""
    with pytest.raises(CourtDocumentError, match=r"court\[0\]"):
        parse_court_document(text)


def test_both_judge_and_expert_rejects():
    text = """\
name: bad
court:
  - judge: logodds
    expert: whisper-subs
"""
    with pytest.raises(CourtDocumentError, match=r"court\[0\]"):
        parse_court_document(text)


def test_hears_scalar_int_rejects():
    text = """\
name: bad
court:
  - judge: logodds
    hears: 5
"""
    with pytest.raises(CourtDocumentError, match=r"court\[0\]: hears: must be a list"):
        parse_court_document(text)


def test_hears_scalar_bool_rejects():
    text = """\
name: bad
court:
  - judge: logodds
    hears: true
"""
    with pytest.raises(CourtDocumentError, match=r"court\[0\]: hears: must be a list"):
        parse_court_document(text)


def test_config_list_rejects():
    text = """\
name: bad
court:
  - expert: whisper-subs
    config: []
"""
    with pytest.raises(CourtDocumentError, match=r"court\[0\]: config: must be a mapping"):
        parse_court_document(text)


def test_config_false_rejects():
    text = """\
name: bad
court:
  - expert: whisper-subs
    config: false
"""
    with pytest.raises(CourtDocumentError, match=r"court\[0\]: config: must be a mapping"):
        parse_court_document(text)


def test_config_absent_defaults_to_empty_dict():
    text = """\
name: ok
court:
  - expert: whisper-subs
"""
    doc = parse_court_document(text)
    assert doc.root.config == {}


def test_pydantic_error_translated_single_line_no_url():
    text = """\
name: bad
court:
  - expert: 123
"""
    with pytest.raises(CourtDocumentError) as excinfo:
        parse_court_document(text)
    message = str(excinfo.value)
    assert "court[0]" in message
    assert "https://" not in message
    assert "\n" not in message


def test_missing_name_raises_court_document_error():
    text = """\
court:
  - expert: whisper-subs
"""
    with pytest.raises(CourtDocumentError, match=r"name"):
        parse_court_document(text)


def test_unknown_key_rejects():
    text = """\
name: bad
court:
  - expert: whisper-subs
    frobnicate: true
"""
    with pytest.raises(CourtDocumentError, match=r"court\[0\]"):
        parse_court_document(text)


def test_nested_error_carries_full_path():
    text = """\
name: bad
court:
  - judge: logodds
    hears:
      - expert: whisper-subs
      - judge: linear
"""
    with pytest.raises(CourtDocumentError, match=r"court\[0\]\.hears\[1\]"):
        parse_court_document(text)


def test_snippets_section_ignored():
    text = """\
name: with-snippets
snippets:
  shared_config: &shared_config
    model: whisper-large

court:
  - expert: whisper-subs
    config: *shared_config
"""
    doc = parse_court_document(text)
    assert doc.name == "with-snippets"
    assert doc.root.config == {"model": "whisper-large"}


def test_yaml_anchor_dedupes_config():
    text = """\
name: anchors
court:
  - judge: logodds
    hears:
      - expert: subs-llm
        config: &common {provider: ollama, model: qwen2.5}
      - expert: transcript-llm
        config: *common
"""
    doc = parse_court_document(text)
    first, second = doc.root.hears
    assert first.config == {"provider": "ollama", "model": "qwen2.5"}
    assert second.config == {"provider": "ollama", "model": "qwen2.5"}
    assert first.config == second.config
