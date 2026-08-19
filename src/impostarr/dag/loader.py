"""Court loader: discovers installed court packages as data, never code, and
resolves one into a registry-validated `CourtDocument`.

Mirrors the spec's "Court distribution: data-only wheels" section
(`docs/specs/2026-08-19-court-design.md`) exactly. A court ships as an
ordinary pip package (so its expert/judge deps install via `Requires-Dist`),
but the package itself contributes no executable code: discovery goes
through `importlib.metadata` only, and the `impostarr.courts` entry point is
**never `ep.load()`ed** -- unlike expert/judge entry points, whose whole
point is to be `load()`ed into a class. A court's entry-point *value* is a
file pointer, `<package>:court.yml` (`ep.module` = the package, `ep.attr` =
the filename), resolved through the owning `Distribution`'s `files`/
`locate_file` and read as plain text, then handed to
`impostarr.dag.document.parse_court_document`. Python in the wheel never
executes as a result of loading a court.

Data-only enforcement: for any distribution that declares an
`impostarr.courts` entry point, every `__init__.py` (any depth) must be 0
bytes -- decided by `RECORD`'s recorded byte size being exactly `0` (not by
parsing/stripping the file's text; a package that wants to pass this check
ships a genuinely empty file, which is what `impostarr_court_default` does)
-- and no other `.py` file may exist at all. Any violation fails the whole
distribution with the offending filename named in the error. This check
only runs for distributions that declare a court entry point -- unrelated
installed packages (fastapi, pydantic, ...) are not scanned.

Fail-closed on an unreadable file list: `Distribution.files` is `None`
(not `[]`) when the distribution has no `RECORD` (or equivalent) to read --
that means "unverifiable", not "zero files", and a court distribution with
no way to enumerate its files is rejected outright rather than treated as
compliant.

Isolation: a distribution that fails the data-only check, can't be read
(`_read_court_text` wraps `FileNotFoundError`/`OSError` as
`CourtLoaderError`, naming the distribution and the entry-point pointer), or
fails to parse is logged (`logger.exception`) and skipped by
`_discover_documents` -- one bad community wheel never blocks the others,
matching `plugins/loader.py`'s disable-the-plugin-not-the-app convention.
That isolation applies to *loading* failures only: two distributions that
each load successfully but publish the same document `name:` is a fail-closed
case, raised by `load_court` (not discovery) when that name is requested,
naming every distribution that published it.

`load_court(name, registry)` finds the document whose `name:` matches (error
lists the available names otherwise), then validates every node against a
`Registry` of already-loaded experts/judges: the plugin name must resolve,
and the node's `config:` must validate against that plugin's config model
(judges: the `config_model` ClassVar; experts: the same `config_model` class
attribute consulted by `plugins/loader.py`'s `load_plugins` -- `None` means
the plugin takes no config and `config:` is ignored, exactly as
`load_plugins` ignores unvalidated options for such plugins). A validation
failure names the node's `node_path` and the plugin's field list, so the
message doubles as the "which args can I use" answer.

`Registry` is keyed by **entry-point name** in both `experts` and `judges`
dicts -- that's the canonical name a court document's `judge:`/`expert:` key
references. `load_judges()` (`plugins/loader.py`) already returns a
name-keyed dict; `load_plugins()` returns a list, so `build_registry` here
keys each `LoadedPlugin` by `loaded.plugin.name` (the class attribute every
in-repo expert sets equal to its own entry-point name by convention -- see
`plugins/loader.py`'s docstring). This keying helper lives here, not in
`plugins/loader.py`, since only the court loader needs a name-keyed view of
experts.

`CourtLoaderError` subclasses `document.CourtDocumentError` so callers catch
one exception family across parsing and registry validation.

Import-graph note: this module reaches into `..plugins.base`/`..plugins.judge`/
`..plugins.loader`, which is the opposite direction from the edge
`plugins/judge.py` already has into `impostarr.dag` (see `candidates.py`'s
docstring and `tests/test_import_order.py`). It stays safe only because
`dag/__init__.py` does **not** import this module -- `impostarr.dag` (the
package) has no edge into `impostarr.plugins`, so importing it never chases
into this file. Callers must `import impostarr.dag.loader` (or
`from impostarr.dag import loader`) explicitly; do not add this module to
`dag/__init__.py`'s re-exports, or `import impostarr.dag` gains a transitive
edge into `impostarr.plugins` and reopens the cycle those guard tests pin.

No caching, no file watching, no manifest handling beyond the single
entry-point pointer -- courts are read fresh on every `load_court` call,
which is fine since it only happens at startup (Task 11).

**Config merge rule** (spec: "Config merge rule"). `load_court`'s optional
`expert_overrides` parameter is `settings.experts` -- operator-local,
per-expert options (endpoints, credentials, model choices) keyed by expert
plugin name. Every expert node's effective config is the court document's
own `config:` (behavioural intent, shareable) overlaid by
`expert_overrides[node.plugin]` (deployment infra, operator-local) --
**operator wins on key conflict**. The merge happens here, before
registry/config-model validation, so a validation error always describes
the *effective* config a node will actually run with, not the document's
bare one; judge nodes are never touched (overrides are keyed by expert
plugin name and `_apply_expert_overrides` only ever matches expert nodes).
An override key naming an expert the resolved court tree never hears is
harmless (a no-op -- nothing to merge it onto) but logged as a warning,
since it's more likely a stale/typo'd `experts:` entry than intentional.

**Secrets never live in court documents** (spec: "Secrets never live in
court documents"). `_check_no_secrets` walks the court document's OWN
`config:` values (called before the overlay is applied) and rejects any
expert node whose config contains a key from `_SECRET_KEYS`
(`api_key`/`password`/`token`/`credential`/`secret`) -- court documents are
shareable, so a credential baked into one would leak to everyone who
installs it. Checking only the pre-overlay tree means the operator's own
`expert_overrides` -- the correct place for a real credential -- is exempt
by construction, never scanned.
"""

from __future__ import annotations

import importlib.metadata as importlib_metadata
import importlib.util
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from importlib.metadata import Distribution
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from ..plugins.judge import JudgePlugin
from ..plugins.loader import LoadedPlugin
from .document import CourtDocument, CourtDocumentError, CourtNode, parse_court_document

logger = logging.getLogger(__name__)

COURT_ENTRY_POINT_GROUP = "impostarr.courts"

# Config keys forbidden in a court document's own `config:` (see the module
# docstring's "Secrets never live in court documents"). Operator overlays
# (`expert_overrides`) are exempt -- that's where these belong.
_SECRET_KEYS = frozenset({"api_key", "password", "token", "credential", "secret"})


class CourtLoaderError(CourtDocumentError):
    """A court failed to load: unknown court name, a wheel that isn't
    data-only, an unresolvable plugin reference, or a `config:` that fails
    the referenced plugin's config model. Always names the offending
    `node_path` (or the court name / distribution, for document-level
    failures)."""


@dataclass
class Registry:
    """Already-loaded plugins available to validate a court document
    against, keyed by entry-point name in both dicts -- the canonical name
    a court document's `judge:`/`expert:` key references."""

    experts: dict[str, LoadedPlugin]
    judges: dict[str, JudgePlugin]


def build_registry(
    experts: list[LoadedPlugin], judges: dict[str, JudgePlugin]
) -> Registry:
    """Keys `load_plugins()`'s list by each plugin's `name` attribute (its
    entry-point name by convention). `load_judges()` is already name-keyed
    and passed through unchanged."""
    return Registry(
        experts={loaded.plugin.name: loaded for loaded in experts}, judges=judges
    )


def _distributions() -> Iterable[Distribution]:
    """Seam for tests: real `importlib.metadata.distributions()` by
    default, monkeypatched to scan a fake wheel-shaped directory tree."""
    return importlib_metadata.distributions()


def _check_data_only(dist: Distribution) -> None:
    if dist.files is None:
        raise CourtLoaderError(
            f"{dist.name}: cannot verify data-only court wheel: "
            "no file list (RECORD) in metadata"
        )
    for f in dist.files:
        if f.suffix != ".py":
            continue
        if f.name == "__init__.py" and f.size == 0:
            continue
        raise CourtLoaderError(
            f"court distribution {dist.name!r} ships Python module {f} "
            "(courts must be data-only: at most one empty __init__.py, "
            "0 bytes)"
        )


def _locate_court_file(dist: Distribution, ep_module: str, ep_attr: str) -> Path:
    """Resolves the on-disk path for a court document pointer.

    `Distribution.locate_file` is the documented mechanism and is correct
    for a real (non-editable) wheel install -- the package's files are
    physically present under the resolved path. It is NOT correct for an
    editable install produced by plain `uv sync` (this repo's own dev/CI
    workflow): hatchling's default editable strategy installs a single
    `sys.path`-appending `.pth` file with no per-file RECORD entries for the
    package's real source tree, so `locate_file` computes a path that never
    exists on disk. When that happens, fall back to
    `importlib.util.find_spec`, which resolves a package's on-disk location
    via the same import-system finders `sys.path` already uses --
    `find_spec` never executes `__init__.py` (it only locates), so the
    "court packages never execute" invariant holds under either path.
    """
    relpath = f"{ep_module.replace('.', '/')}/{ep_attr}"
    record_path = Path(dist.locate_file(relpath))
    if record_path.exists():
        return record_path
    spec = importlib.util.find_spec(ep_module)
    if spec is not None and spec.submodule_search_locations:
        for location in spec.submodule_search_locations:
            candidate = Path(location) / ep_attr
            if candidate.exists():
                return candidate
    return record_path


def _read_court_text(dist: Distribution, ep_module: str, ep_attr: str) -> str:
    path = _locate_court_file(dist, ep_module, ep_attr)
    try:
        return path.read_text()
    except OSError as exc:
        raise CourtLoaderError(
            f"{dist.name}: cannot read court document at {ep_module}:{ep_attr}: {exc}"
        ) from exc


def discover_court_documents() -> list[CourtDocument]:
    """Every successfully loaded court document, across all installed court
    distributions. A distribution/entry point that fails the data-only
    check, can't be read, or doesn't parse is logged and skipped -- one bad
    community wheel never blocks the others, mirroring `plugins/loader.py`'s
    disable-the-plugin-not-the-app convention."""
    return [doc for _, doc in _discover_documents()]


def _discover_documents() -> list[tuple[str, CourtDocument]]:
    found: list[tuple[str, CourtDocument]] = []
    for dist in _distributions():
        eps = [ep for ep in dist.entry_points if ep.group == COURT_ENTRY_POINT_GROUP]
        if not eps:
            continue
        try:
            _check_data_only(dist)
        except CourtDocumentError:
            logger.exception(
                "court distribution %r failed the data-only check; skipping", dist.name
            )
            continue
        for ep in eps:
            try:
                text = _read_court_text(dist, ep.module, ep.attr)
                doc = parse_court_document(text)
            except CourtDocumentError:
                logger.exception(
                    "court distribution %r entry point %r failed to load; skipping",
                    dist.name,
                    ep.name,
                )
                continue
            found.append((dist.name, doc))
    return found


def load_court(
    name: str,
    registry: Registry,
    expert_overrides: Mapping[str, Mapping[str, Any]] | None = None,
) -> CourtDocument:
    found = _discover_documents()
    matches = [(dist_name, doc) for dist_name, doc in found if doc.name == name]
    if not matches:
        available = sorted({doc.name for _, doc in found})
        raise CourtLoaderError(f"unknown court {name!r}; available courts: {available}")
    if len(matches) > 1:
        sources = sorted({dist_name for dist_name, _ in matches})
        raise CourtLoaderError(
            f"court name {name!r} is published by multiple distributions: {sources}"
        )

    _, doc = matches[0]
    overrides = expert_overrides or {}
    _check_no_secrets(doc.root)
    merged_root = _apply_expert_overrides(doc.root, overrides)
    _validate_node(merged_root, registry)
    _warn_unused_overrides(merged_root, overrides)
    return doc.model_copy(update={"root": merged_root})


def _check_no_secrets(node: CourtNode) -> None:
    if node.kind == "expert":
        bad = _SECRET_KEYS & set(node.config)
        if bad:
            raise CourtLoaderError(
                f"{node.node_path}: config for {node.plugin!r} contains secret key(s) "
                f"{sorted(bad)}; secrets never live in court documents; put it in "
                "impostarr.yml experts:"
            )
        return
    for child in node.hears:
        _check_no_secrets(child)


def _apply_expert_overrides(
    node: CourtNode, overrides: Mapping[str, Mapping[str, Any]]
) -> CourtNode:
    if node.kind == "expert":
        overlay = overrides.get(node.plugin)
        if not overlay:
            return node
        return node.model_copy(update={"config": {**node.config, **overlay}})
    hears = [_apply_expert_overrides(child, overrides) for child in node.hears]
    return node.model_copy(update={"hears": hears})


def _expert_plugin_names(node: CourtNode) -> set[str]:
    if node.kind == "expert":
        return {node.plugin}
    names: set[str] = set()
    for child in node.hears:
        names |= _expert_plugin_names(child)
    return names


def _warn_unused_overrides(node: CourtNode, overrides: Mapping[str, Mapping[str, Any]]) -> None:
    heard = _expert_plugin_names(node)
    for name in overrides:
        if name not in heard:
            logger.warning(
                "settings.experts[%r] is configured but no expert node in this court "
                "hears it; ignored",
                name,
            )


def _validate_node(node: CourtNode, registry: Registry) -> None:
    if node.kind == "expert":
        loaded = registry.experts.get(node.plugin)
        if loaded is None:
            raise CourtLoaderError(
                f"{node.node_path}: unknown expert {node.plugin!r}; "
                f"available experts: {sorted(registry.experts)}"
            )
        _validate_config(node, type(loaded.plugin).config_model)
        return

    judge = registry.judges.get(node.plugin)
    if judge is None:
        raise CourtLoaderError(
            f"{node.node_path}: unknown judge {node.plugin!r}; "
            f"available judges: {sorted(registry.judges)}"
        )
    _validate_config(node, type(judge).config_model)
    for child in node.hears:
        _validate_node(child, registry)


def _validate_config(node: CourtNode, config_model: type[BaseModel] | None) -> None:
    if config_model is None:
        return
    try:
        config_model(**node.config)
    except ValidationError as exc:
        fields = sorted(config_model.model_fields)
        raise CourtLoaderError(
            f"{node.node_path}: config for {node.plugin!r} is invalid: "
            f"{_first_error(exc)}; valid fields: {fields}"
        ) from exc


def _first_error(exc: ValidationError) -> str:
    first: dict[str, Any] = exc.errors()[0]
    field = ".".join(str(part) for part in first["loc"]) or "?"
    return f"{field}: {first['msg']}"
