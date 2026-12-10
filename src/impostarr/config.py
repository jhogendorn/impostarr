"""Configuration models and loading for Impostarr.

Single YAML file (default `/config/impostarr.yml`, overridable via the
`path` argument to `load_settings` or the `IMPOSTARR_CONFIG` env var), with
env overrides `IMPOSTARR__SECTION__KEY` (scalars) or JSON for list/object
values. Env always wins over file values.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)

DEFAULT_CONFIG_PATH = Path("/config/impostarr.yml")


class PathMapping(BaseModel):
    sonarr: str
    local: str


class SonarrInstance(BaseModel):
    name: str
    url: str
    api_key: str
    path_mappings: list[PathMapping] = Field(default_factory=list)
    staging_dir: str
    watch_dirs: list[str] = Field(default_factory=list)  # empty = all
    poll_interval_s: int = 300
    auto_remap: bool = False
    auto_replace: bool = False


class Thresholds(BaseModel):
    quarantine: float = 0.8
    auto: float = 0.4
    alt: float = 0.8
    alt_margin: float = 0.2
    auto_min_evidence: int = 2
    phash_store: float = 0.9


class ExtensionsConfig(BaseModel):
    # Pinned pip specs for external expert/judge/court packages, installed
    # at boot into a dedicated venv overlay (replaces the pre-court-engine
    # `plugins.sources`). Supports git+https://...@tag#subdirectory=... specs
    # -- pip shells out to `git` for those, which the image installs for
    # exactly this reason.
    sources: list[str] = Field(default_factory=list)


class RefSubsConfig(BaseModel):
    api_key: str | None = None
    username: str | None = None
    password: str | None = None
    daily_quota: int = 20
    cache_dir: str | None = None
    manual_dir: str | None = None
    # Fallback language preference order (ISO 639-1), tried after whatever
    # language a caller passes to RefSubService.get() (e.g. a transcript's
    # detected language) -- see refsubs.py's module docstring.
    languages: list[str] = Field(default_factory=lambda: ["en"])
    # OpenSubtitles enforces per-key rate limits in the ballpark of 5
    # req/s (tighter still for login, handled separately). Concurrent
    # get() callers used to stampede /download with no pacing at all,
    # producing 429s in production once whisper-subs started gathering
    # several episodes' worth of lookups at once.
    min_request_interval_s: float = 1.1
    # Provider order; each is fed the maparr episode's `resources.subtitles`
    # links of the same name. gestdown (keyless, no quota) before the
    # quota-limited OpenSubtitles.
    providers: list[str] = Field(default_factory=lambda: ["gestdown", "opensubtitles"])


class MaparrConfig(BaseModel):
    # Base URL of the maparr service (e.g. "http://localhost:8585"). Required
    # at startup -- `bootstrap.build_engine` refuses an empty url with a
    # RuntimeError (there is no fallback mode; see
    # docs/specs/2026-09-03-maparr-design.md). `load_settings` itself does
    # not validate this, so tools/tests can build a bare `Settings` without
    # maparr configured.
    url: str = ""
    # Sent as `X-Api-Key` on every maparr request except health.
    api_key: str = ""
    # How long `MaparrClient` memoises a successful document lookup before
    # re-fetching it.
    cache_ttl_s: int = 600
    # Per-request HTTP timeout for the maparr client.
    timeout_s: float = 5.0


class ApiKeyEntry(BaseModel):
    name: str
    key: str


class AuthConfig(BaseModel):
    trusted_header: str | None = None
    group_header: str | None = None
    required_group: str | None = None
    api_keys: list[ApiKeyEntry] = Field(default_factory=list)


class DbConfig(BaseModel):
    dsn: str | None = None  # absent -> SQLite


class TrashConfig(BaseModel):
    enabled: bool = True
    dir: Path = Path("/trash")
    retention_days: int = 14


class ThrottleConfig(BaseModel):
    # "HH-HH" hour range (0-23, UTC, both bounds inclusive), wrapping past
    # midnight allowed (e.g. "22-06"); None = always active. See
    # throttle.in_active_hours.
    active_hours: str | None = None
    # Max job claims per rolling hour across the whole worker pool; None =
    # unlimited. See throttle.TokenBucket.
    jobs_per_hour: int | None = None
    # Runtime-only pause flag: startup default from config, but flipped by
    # POST /api/v1/pause|resume without touching the config file (routes.py
    # mutates this instance in place; the worker pool reads it live).
    paused: bool = False


class WorkersConfig(BaseModel):
    pool_size: int = 2
    # Transcriber backend selection: entry-point name in the
    # `impostarr.transcribers` group ("faster-whisper" | "whisper-cpp" |
    # "remote" | "none", or a third-party backend). See
    # `impostarr.plugins.transcribers.load_transcriber`.
    #
    # "whisper-cpp" and "remote" work out of the box in the published
    # image. "faster-whisper" needs its dependency installed first -- it is
    # not bundled, because it costs 322 MB and measured no better at
    # picking the right episode (see docker/Dockerfile's header). Add
    # `faster-whisper` to `extensions.sources` and it becomes importable,
    # or build an image with the `whisper` extra. Choosing a backend whose
    # dependency is missing degrades to NullTranscriber with a log line,
    # it does not crash startup.
    transcriber: str = "whisper-cpp"
    # Backend-specific options, keyed by whatever the chosen backend reads
    # (e.g. whisper-cpp: pywhispercpp params like `language`/`use_gpu`;
    # remote: `base_url`/`api_key`/`model`/`timeout_s`).
    transcriber_options: dict = Field(default_factory=dict)
    # whisper_model: model-size name, shared by the faster-whisper and
    # whisper-cpp backends. whisper_device: CPU/CUDA device selector,
    # consumed by the faster-whisper backend only (whisper-cpp's GPU path
    # is a Vulkan source build, toggled via transcriber_options instead).
    # Kept as top-level fields rather than folded into transcriber_options
    # for backward compatibility with existing configs.
    whisper_model: str = "small"
    whisper_device: str = "auto"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="IMPOSTARR__", env_nested_delimiter="__", yaml_file=DEFAULT_CONFIG_PATH
    )

    sonarr: list[SonarrInstance] = Field(default_factory=list)
    thresholds: Thresholds = Field(default_factory=Thresholds)
    # Name of the installed court (`impostarr.courts` entry point) that
    # decides which experts/judges run and how their opinions fuse into a
    # score. See docs/specs/2026-08-19-court-design.md.
    court: str = "default"
    extensions: ExtensionsConfig = Field(default_factory=ExtensionsConfig)
    # Operator-local per-expert options (endpoints, credentials, model
    # choices), keyed by expert plugin name -- deployment infra that a
    # shareable court document must never carry. Overlaid onto the loaded
    # court's expert nodes at startup, operator wins on conflict (see
    # `dag.loader.load_court`'s "Config merge rule").
    experts: dict[str, dict[str, Any]] = Field(default_factory=dict)
    refsubs: RefSubsConfig = Field(default_factory=RefSubsConfig)
    maparr: MaparrConfig = Field(default_factory=MaparrConfig)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    db: DbConfig = Field(default_factory=DbConfig)
    workers: WorkersConfig = Field(default_factory=WorkersConfig)
    trash: TrashConfig = Field(default_factory=TrashConfig)
    throttle: ThrottleConfig = Field(default_factory=ThrottleConfig)

    # Strongly recommended for first runs against a real library: no files
    # are touched, no Sonarr state is changed; every action is logged as
    # "DRY-RUN would ...". Scoping: only Sonarr API mutations and
    # media-library filesystem operations are suppressed — Impostarr's own
    # database and asset extraction (transcripts, framegrabs, phash corpus)
    # still run, since those are impostarr's own artifacts, not the library.
    dry_run: bool = False

    # When true, `scoring.route()` never returns an auto decision: every
    # remediation candidate demotes to quarantine with a proposed action
    # for human approval, regardless of the per-instance auto_remap/
    # auto_replace flags.
    approval_required: bool = False

    state_dir: Path = Path("/config")
    assets_dir: Path = Path("/assets")
    models_dir: Path = Path("/models")

    @model_validator(mode="after")
    def _unique_sonarr_names(self) -> Settings:
        names = [instance.name for instance in self.sonarr]
        if len(names) != len(set(names)):
            raise ValueError(f"duplicate sonarr instance names: {names}")
        return self

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Env must win over the YAML file, so the YAML source sits below
        # env_settings in priority order.
        return (
            init_settings,
            env_settings,
            YamlConfigSettingsSource(settings_cls),
            dotenv_settings,
            file_secret_settings,
        )


def load_settings(path: Path | None = None) -> Settings:
    """Load Settings from YAML (if present) with env overrides applied.

    Path resolution: `path` arg, else `IMPOSTARR_CONFIG` env var, else
    `/config/impostarr.yml`. A missing file yields defaults (plus any env
    overrides) rather than raising.
    """
    resolved = path if path is not None else Path(os.environ.get("IMPOSTARR_CONFIG", str(DEFAULT_CONFIG_PATH)))

    # settings_customise_sources is a classmethod without access to
    # per-call state, so the resolved yaml path is threaded through via a
    # throwaway subclass's model_config (YamlConfigSettingsSource falls
    # back to settings_cls.model_config["yaml_file"] when not passed
    # explicitly).
    class _SettingsWithYaml(Settings):
        model_config = SettingsConfigDict(**{**Settings.model_config, "yaml_file": resolved})

    return _SettingsWithYaml()
