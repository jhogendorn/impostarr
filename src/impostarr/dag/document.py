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
- experts carry no `hears:`; judges carry a non-empty `hears:`;
- no unrecognized node keys.
`config:` is opaque at this layer — its keys are never inspected. Whether a
plugin exists and whether `config` matches that plugin's schema is Task 6's
job, which needs a registry this module deliberately does not have.

`node_path` derivation: purely positional —
`court[0]`, `court[0].hears[<i>]`, `court[0].hears[<i>].hears[<j>]`, ... —
stable across runs of the same document text and independent of `label`
(labels are for humans; paths are the identity used for persistence and
caching once the executor exists, so they must never move under a rename).
The `court:` list is constrained to exactly one element, so the root is
always `court[0]`.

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
from pydantic import BaseModel, Field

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
    return CourtDocument(name=data.get("name"), root=root)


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
    config = raw.get("config") or {}
    label = raw.get("label")
    hears_raw = raw.get("hears")

    if kind == "expert":
        if hears_raw:
            raise CourtDocumentError(f"{path}: expert nodes must not have hears:")
        hears: list[CourtNode] = []
    else:
        if not hears_raw:
            raise CourtDocumentError(f"{path}: judge nodes require a non-empty hears:")
        hears = [_parse_node(child, f"{path}.hears[{i}]") for i, child in enumerate(hears_raw)]

    return CourtNode(
        node_path=path, kind=kind, plugin=plugin, config=config, label=label, hears=hears
    )
