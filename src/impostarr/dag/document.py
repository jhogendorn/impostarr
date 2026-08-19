"""Court document schema: parses a court's YAML text into a validated node tree.

Mirrors the spec's "Court document grammar" section. A court document is the
data-only distributable described in the spec's "Court distribution"
section — this module only ever sees text, never a filesystem or an entry
point; the loader (Task 6, `dag/loader.py`) is what turns an installed court
package into text for this module, and layers registry-dependent validation
(does the plugin exist, does `config` match its schema) on top of what's
checked here.

Validation performed HERE, with no plugin registry in scope:
- exactly one root node in `court:` (multiple roots must be wrapped in a
  judge — the error message says so);
- exactly one of `judge:`/`expert:` per node;
- experts must not carry a `hears:` key at all — its mere *presence* is the
  violation, regardless of value, so `hears: []` and `hears: null` under an
  `expert:` are rejected exactly like a populated list; judges require a
  `hears:` that is present *and* non-empty (`hears: []` and a missing/null
  `hears:` are both rejected, with the same message);
- no unrecognized node keys.
`config:` is opaque at this layer — its keys are never inspected. Whether a
plugin exists and whether `config` matches that plugin's schema is Task 6's
job, which needs a registry this module deliberately does not have.

Every parse failure raises `CourtDocumentError` with a location prefix —
either a node's `node_path` or `"document:"` for document-level structure
(missing/invalid `name:`, a non-mapping top level). Pydantic's own
`ValidationError` from constructing `CourtNode`/`CourtDocument` is caught
and rewrapped so no bare pydantic error ever escapes this module.

`node_path` derivation: purely positional —
`court[0]`, `court[0].hears[<i>]`, `court[0].hears[<i>].hears[<j>]`, ... —
stable across runs of the same document text and independent of `label`
(labels are for humans; paths are the identity used for persistence and
caching once the executor exists, so they must never move under a rename).
The `court:` list is constrained to exactly one element, so the root is
always `court[0]`. Per the spec, `node_path` is only the tree-structural
half of a node's persistence/caching identity; the other half — a
fingerprint of its `config:` — is the executor's job (Task 8), not this
module's, since this layer never inspects `config:` contents.

Top-level `snippets:` is a semantically-ignored parking spot for YAML
anchors (see the spec's "Court document grammar" section) — this module
never reads it. Anchors/aliases are resolved by PyYAML's `safe_load` before
this module sees the data, so a `config:` reused via `*anchor` simply
appears at both use sites already-expanded; no special handling is needed
here.
"""

from __future__ import annotations

from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, ValidationError

_KNOWN_NODE_KEYS = {"judge", "expert", "config", "hears", "label"}


class CourtDocumentError(ValueError):
    """A court document failed grammar validation.

    The message always includes the offending node's `node_path` (or
    `"court"` for document-level structure like the root-count check).
    """


class CourtNode(BaseModel):
    node_path: str
    kind: Literal["judge", "expert"]
    plugin: str
    config: dict[str, Any] = Field(default_factory=dict)
    label: str | None = None
    hears: list[CourtNode] = Field(default_factory=list)


class CourtDocument(BaseModel):
    name: str
    root: CourtNode


CourtNode.model_rebuild()


def parse_court_document(text: str) -> CourtDocument:
    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        raise CourtDocumentError("document: expected a YAML mapping at the top level")

    roots = data.get("court")
    if not isinstance(roots, list) or len(roots) != 1:
        got = len(roots) if isinstance(roots, list) else 0
        raise CourtDocumentError(
            f"court: expected exactly one root node, got {got} "
            "(wrap multiple roots in a judge)"
        )

    root = _parse_node(roots[0], "court[0]")
    try:
        return CourtDocument(name=data.get("name"), root=root)
    except ValidationError as exc:
        raise _translate_validation_error("document", exc) from exc


def _translate_validation_error(prefix: str, exc: ValidationError) -> CourtDocumentError:
    """One error voice: pydantic's multi-line, URL-bearing dump never escapes
    this module. Only the first error is surfaced — enough to point the
    author at the fix — as `{prefix}: {field}: {msg}`.
    """
    first = exc.errors()[0]
    field = ".".join(str(part) for part in first["loc"]) or "?"
    return CourtDocumentError(f"{prefix}: {field}: {first['msg']}")


def _parse_node(raw: Any, path: str) -> CourtNode:
    if not isinstance(raw, dict):
        raise CourtDocumentError(f"{path}: expected a mapping")

    unknown = set(raw) - _KNOWN_NODE_KEYS
    if unknown:
        raise CourtDocumentError(f"{path}: unknown key(s) {sorted(unknown)}")

    has_judge = "judge" in raw
    has_expert = "expert" in raw
    if has_judge == has_expert:
        raise CourtDocumentError(f"{path}: node must have exactly one of judge:/expert:")

    kind: Literal["judge", "expert"] = "judge" if has_judge else "expert"
    plugin = raw[kind]
    config = raw.get("config", {})
    if not isinstance(config, dict):
        raise CourtDocumentError(f"{path}: config: must be a mapping")
    label = raw.get("label")

    if kind == "expert":
        if "hears" in raw:
            raise CourtDocumentError(f"{path}: expert nodes must not have hears:")
        hears: list[CourtNode] = []
    else:
        hears_raw = raw.get("hears")
        if not hears_raw:
            raise CourtDocumentError(f"{path}: judge nodes require a non-empty hears:")
        if not isinstance(hears_raw, list):
            raise CourtDocumentError(f"{path}: hears: must be a list")
        hears = [_parse_node(child, f"{path}.hears[{i}]") for i, child in enumerate(hears_raw)]

    try:
        return CourtNode(
            node_path=path, kind=kind, plugin=plugin, config=config, label=label, hears=hears
        )
    except ValidationError as exc:
        raise _translate_validation_error(path, exc) from exc
