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

Data-only enforcement: for the top-level package backing an
`impostarr.courts` entry point's module (`ep.module.split(".")[0]`), every
`__init__.py` (any depth) must be 0 bytes -- decided by `RECORD`'s recorded
byte size being exactly `0` (not by parsing/stripping the file's text; a
package that wants to pass this check ships a genuinely empty file, which
is what `impostarr_court_default` does) -- and no other `.py` file may
exist at all. Any violation fails that entry point's court with the
offending filename named in the error. The scan is scoped to the entry
point's own top-level package, not the whole distribution: this repo ships
`impostarr_court_default` inside the SAME distribution as core `impostarr`
code and every other in-repo expert/judge package (one wheel, per
`pyproject.toml`'s `[tool.hatch.build.targets.wheel]`), so a
whole-distribution scan would reject the in-repo default court over code
it has nothing to do with. Scoping by top-level package preserves the
actual property this check protects -- the court's own package contributes
no code -- and is equivalent to a whole-distribution scan for the common
external-court-wheel case, where the distribution IS that one package.
Unrelated installed packages (fastapi, pydantic, ...) are never scanned.

**RECORD-only blind spot (reviewer-verified live against this repo's own
`uv sync` venv).** `_check_data_only`'s scan trusts `RECORD`'s own
self-reported file list and sizes -- for a real (non-editable) wheel
install that's authoritative, but under an editable install (this repo's
own dev/CI shape, see `_locate_court_file` below) `RECORD` lists only a
single `.pth` redirect, with no entries at all for the package's real
source tree. `_check_data_only` therefore passes VACUOUSLY for the whole
distribution in that case -- it never sees the real files. Wherever
`_locate_court_file`'s fallback resolves a court file OUTSIDE of `RECORD`,
`_check_data_only_on_disk` re-applies this same rule directly against the
resolved package directory on disk -- the stronger check, since it can't
be fooled by a `RECORD` that simply doesn't mention the file in question.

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
A judge declaring `scoped_children` is also checked there: it must be
`order_sensitive`, and each scoped position an expert whose plugin
`accepts_scope`.

`load_court_from_path(path, registry)` is the same validation contract
applied to a single YAML file instead of an installed entry point --
skipping entry-point discovery (and therefore the data-only wheel scan)
entirely, since a bare file has no package for stray Python to hide in. Both
functions funnel into the same internal `_resolve_document` tail, so the
checks and their order can't drift between the two entry points; see
`load_court_from_path`'s own docstring for the data-only reconciliation.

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
installs it. The scan (`_find_secret_key_paths`) recurses through nested
dicts AND lists, any depth -- a top-level-only scan misses real config
shapes like the LLM experts' `providers: [{api_key: ...}, ...]` failover
list -- and the raised error names the full nested path (e.g.
`config.providers[0].api_key`), not just the bare key. Checking only the
pre-overlay tree means the operator's own `expert_overrides` -- the
correct place for a real credential, however deeply nested -- is exempt
by construction, never scanned.
"""

from __future__ import annotations

import importlib.metadata as importlib_metadata
import importlib.util
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from importlib.machinery import ModuleSpec
from importlib.metadata import Distribution
from pathlib import Path
from typing import Any

import yaml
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


def _check_data_only(dist: Distribution, ep_module: str) -> None:
    if dist.files is None:
        raise CourtLoaderError(
            f"{dist.name}: cannot verify data-only court wheel: "
            "no file list (RECORD) in metadata"
        )
    top = ep_module.split(".")[0]
    for f in dist.files:
        if f.parts[0] != top:
            continue
        if f.suffix != ".py":
            continue
        if f.name == "__init__.py" and f.size == 0:
            continue
        raise CourtLoaderError(
            f"court distribution {dist.name!r} ships Python module {f} "
            "(courts must be data-only: at most one empty __init__.py, "
            "0 bytes)"
        )


def _check_data_only_on_disk(dist: Distribution, package_dir: Path) -> None:
    """The on-disk complement to `_check_data_only`, for the editable-install
    blind spot documented in the module docstring: applies the identical
    rule (every `__init__.py`, any depth, must be genuinely 0 bytes on disk;
    no other `.py` file may exist) directly against `package_dir` -- the
    real directory `_locate_court_file`'s fallback just resolved a court
    file from, outside of `RECORD`'s knowledge entirely. Only called from
    that fallback path, and only for the single-segment module names it
    permits (see `_locate_via_find_spec`)."""
    for path in package_dir.rglob("*.py"):
        if path.name == "__init__.py" and path.stat().st_size == 0:
            continue
        raise CourtLoaderError(
            f"court distribution {dist.name!r} ships Python module {path} "
            "on disk, outside RECORD (courts must be data-only: at most "
            "one empty __init__.py, 0 bytes)"
        )


def _find_spec(module_name: str) -> ModuleSpec | None:
    """Seam for tests: real `importlib.util.find_spec` by default,
    monkeypatched to simulate an unexpected failure."""
    return importlib.util.find_spec(module_name)


def _locate_via_find_spec(
    dist: Distribution, ep_module: str, ep_attr: str, record_path: Path
) -> Path:
    """The fallback `_locate_court_file` uses when the `RECORD`-derived path
    doesn't exist (this repo's own `uv sync` editable install, see the
    module docstring).

    Restricted to SINGLE-SEGMENT `ep_module` values only. Reviewer-
    reproduced hazard: `importlib.util.find_spec("pkg.sub")` must import
    the PARENT package (`"pkg"`) first to discover where `"sub"` lives --
    that's ordinary Python import-system behaviour, not a bug in
    `find_spec` itself, but it means a malicious or merely broken parent
    package's `__init__.py` genuinely executes (confirmed live with a
    booby-trapped parent). A single-segment name (`find_spec("pkg")`)
    never has a parent to import, so it's the ONLY case where "this never
    executes anything" is actually true -- a dotted `ep_module` whose
    primary path is missing is rejected outright instead, so the "court
    packages never execute" invariant holds unconditionally rather than
    "usually".

    When `find_spec` does locate a single-segment package, the resolved
    file is additionally checked with `_check_data_only_on_disk` before
    being trusted -- `RECORD`'s own sizes can't be relied on here (see the
    module docstring's "RECORD-only blind spot"), so this is the stronger,
    on-disk version of the same rule.
    """
    if "." in ep_module:
        raise CourtLoaderError(
            f"{dist.name}: cannot locate court.yml for dotted module {ep_module!r} "
            "without importing; ship a wheel with a valid RECORD or use a "
            "top-level package"
        )

    spec = _find_spec(ep_module)
    if spec is None or not spec.submodule_search_locations:
        return record_path

    for location in spec.submodule_search_locations:
        package_dir = Path(location)
        candidate = package_dir / ep_attr
        if candidate.exists():
            _check_data_only_on_disk(dist, package_dir)
            return candidate
    return record_path


def _locate_court_file(dist: Distribution, ep_module: str, ep_attr: str) -> Path:
    """Resolves the on-disk path for a court document pointer.

    `Distribution.locate_file` is the documented mechanism and is correct
    for a real (non-editable) wheel install -- the package's files are
    physically present under the resolved path. It is NOT correct for an
    editable install produced by plain `uv sync` (this repo's own dev/CI
    workflow): hatchling's default editable strategy installs a single
    `sys.path`-appending `.pth` file with no per-file RECORD entries for the
    package's real source tree, so `locate_file` computes a path that never
    exists on disk. When that happens, `_locate_via_find_spec` is tried --
    see that function's docstring for exactly which cases it accepts and
    why (single-segment module names only) and for the on-disk data-only
    recheck it performs. Any exception the fallback raises that ISN'T
    already a `CourtLoaderError` (an unexpected `find_spec`/filesystem
    failure, not one of the fallback's own deliberate rejections) is
    wrapped as one here too, so a single broken distribution's fallback
    path can never propagate past `_discover_documents`' per-distribution
    isolation.
    """
    relpath = f"{ep_module.replace('.', '/')}/{ep_attr}"
    record_path = Path(dist.locate_file(relpath))
    if record_path.exists():
        return record_path
    try:
        return _locate_via_find_spec(dist, ep_module, ep_attr, record_path)
    except CourtLoaderError:
        raise
    except Exception as exc:
        raise CourtLoaderError(
            f"{dist.name}: cannot locate {ep_module}:{ep_attr} via fallback: {exc}"
        ) from exc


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
        for ep in eps:
            try:
                _check_data_only(dist, ep.module)
            except CourtDocumentError:
                logger.exception(
                    "court distribution %r entry point %r failed the data-only "
                    "check; skipping",
                    dist.name,
                    ep.name,
                )
                continue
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
    return _resolve_document(doc, registry, expert_overrides)


def load_court_from_path(
    path: Path,
    registry: Registry,
    expert_overrides: Mapping[str, Mapping[str, Any]] | None = None,
) -> CourtDocument:
    """The path-based counterpart to `load_court`: reads and validates a
    single YAML file directly, instead of resolving an installed
    `impostarr.courts` entry point (CLI `--court somefile.yml`; evaluate
    harness Task 6).

    Runs the exact same validation pipeline as entry-point loading, in the
    same order -- document parse, secret check on the raw document,
    expert-overrides merge, then registry/config-model validation of the
    effective document -- via the shared `_resolve_document` tail; only how
    the raw `CourtDocument` is obtained differs.

    **Reconciling with "courts never execute."** Entry-point loading scans
    the whole court *package* for stray Python (`_check_data_only`) because
    a package can carry importable code alongside its `court.yml` pointer.
    A path court has no package: `path` names one YAML file, and that file
    is the only thing this function ever reads -- nothing else on disk is
    opened, imported, or otherwise executed. The document IS the entire
    package content, so the data-only property holds by construction rather
    than by a scan; the same secret check and registry validation that
    entry-point courts get still run on it (`_resolve_document`), which is
    what actually keeps a path court honest.

    A read failure, malformed YAML (`yaml.YAMLError`), or valid-YAML-but-
    bad-grammar (`document.CourtDocumentError`, raised by
    `parse_court_document`) all surface as `CourtLoaderError` naming
    `path` -- callers only ever need to catch the one loader-error family,
    same as `load_court`. `_discover_documents` (the entry-point path)
    still lets a bare `CourtDocumentError` through unwrapped where it logs
    and skips a distribution; that behaviour is untouched.
    """
    try:
        text = path.read_text()
    except OSError as exc:
        raise CourtLoaderError(f"cannot read court document at {path}: {exc}") from exc
    try:
        doc = parse_court_document(text)
    except (CourtDocumentError, yaml.YAMLError) as exc:
        raise CourtLoaderError(f"{path}: {exc}") from exc
    return _resolve_document(doc, registry, expert_overrides)


def _resolve_document(
    doc: CourtDocument,
    registry: Registry,
    expert_overrides: Mapping[str, Mapping[str, Any]] | None,
) -> CourtDocument:
    """The validation tail shared by `load_court` and `load_court_from_path`
    once each has a raw `CourtDocument` in hand, in contract order: secret
    check on the document's own (pre-overlay) config (see the module
    docstring's "Secrets never live in court documents"), then the operator
    overlay merge, then registry/config-model validation of the merged
    tree (see "Config merge rule") -- validation errors describe the
    *effective* config a node will actually run with, not the document's
    bare one."""
    overrides = expert_overrides or {}
    _check_no_secrets(doc.root)
    merged_root = _apply_expert_overrides(doc.root, overrides)
    _validate_node(merged_root, registry)
    _warn_unused_overrides(merged_root, overrides)
    return doc.model_copy(update={"root": merged_root})


def _check_no_secrets(node: CourtNode) -> None:
    if node.kind == "expert":
        paths = _find_secret_key_paths(node.config, "config")
        if paths:
            raise CourtLoaderError(
                f"{node.node_path}: config for {node.plugin!r} contains secret key(s) "
                f"at {sorted(paths)}; secrets never live in court documents; put it in "
                "impostarr.yml experts:"
            )
        return
    for child in node.hears:
        _check_no_secrets(child)


def _find_secret_key_paths(value: Any, path: str) -> list[str]:
    """Recursively walks a config value -- dicts AND lists, any depth --
    collecting the dotted/bracketed path (e.g. `config.providers[0].api_key`)
    to every key in `_SECRET_KEYS`. A top-level-only scan misses real
    shapes: the LLM experts' `providers:` failover list nests `api_key`
    inside list elements (`providers: [{api_key: ...}, ...]`), and a
    court-document author could equally nest credentials inside an
    ordinary sub-dict. `path` is the already-built path to `value` itself
    (e.g. `"config"` for a node's top-level config dict)."""
    found: list[str] = []
    if isinstance(value, dict):
        for key, sub in value.items():
            if key in _SECRET_KEYS:
                found.append(f"{path}.{key}")
                continue
            found.extend(_find_secret_key_paths(sub, f"{path}.{key}"))
    elif isinstance(value, list):
        for i, item in enumerate(value):
            found.extend(_find_secret_key_paths(item, f"{path}[{i}]"))
    return found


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
    _validate_scoped_children(node, judge, registry)
    for child in node.hears:
        _validate_node(child, registry)


def _validate_scoped_children(node: CourtNode, judge: JudgePlugin, registry: Registry) -> None:
    """A judge that scopes children (`scoped_children`) must be
    `order_sensitive` -- eager scheduling would run them unscoped first -- and
    each scoped position must be an expert whose plugin `accepts_scope`."""
    if not judge.scoped_children:
        return
    if not judge.order_sensitive:
        raise CourtLoaderError(
            f"{node.node_path}: judge {node.plugin!r} scopes children but is not order_sensitive"
        )
    for index in judge.scoped_children:
        child = node.hears[index] if index < len(node.hears) else None
        if child is None or child.kind != "expert":
            raise CourtLoaderError(
                f"{node.node_path}: hears[{index}] of {node.plugin!r} must be an expert node "
                "(the judge scopes it)"
            )
        loaded = registry.experts.get(child.plugin)
        if loaded is not None and not type(loaded.plugin).accepts_scope:
            raise CourtLoaderError(
                f"{child.node_path}: expert {child.plugin!r} does not accept a scope, "
                f"but {node.plugin!r} scopes it"
            )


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
