"""Reference subtitle service.

Shared, link-driven subtitle lookup used by identifier plugins. `get()` takes
a maparr episode id and reads the episode document's `resources.subtitles`
links -- maparr already renders each link for the right numbering system
(gestdown's addic7ed positions, OpenSubtitles' `parent_imdb_id` + the
uploader-side season/episode), so nothing here searches by number. (The old
cache keyed subtitles by a provider-side `SxxEyy`, and subtitle sites number
episodes differently from TVDB, so every cached reference was for a
different episode.)

Lookup order: manual drop-in directory (operator-supplied SRTs, always wins)
-> per-episode cache -> providers in `RefSubsConfig.providers` order
(default gestdown, then OpenSubtitles). Within a provider every link for the
requested language is tried in document order; the first *title-verified*
subtitle wins.

- gestdown (a free, keyless JSON proxy over addic7ed, no quota; maparr files
  its links under `resources.subtitles.addic7ed`): the link
  answers `{"episode": {"title"}, "matchingSubtitles": [...]}`. A row whose
  `episode.title` is `N/A` (gestdown's stray answer for a position outside
  its editorial listing) or does not (nearly) match the expected title is skipped;
  the first `completed` subtitle is downloaded from `downloadUri`.
- OpenSubtitles (JWT-authenticated, paced, daily-quota-reserved): the link
  URL is the `/subtitles` search itself. Results are title-verified against
  `release` + `files[].file_name`: uploads are filed under the uploader's
  claimed numbering and `feature_details` describes the bucket, not the
  upload, so a bucket mixes several episodes (verified live 2026-09-02; see
  `docs/integrations.md` § OpenSubtitles). Results naming a different roster
  episode, or naming none, are never served. Skipped without any request
  when no api key / username / password is configured, so a gestdown-only
  deployment works.

Without `episode_title` nothing can be verified: gestdown accepts its first
completed subtitle and OpenSubtitles falls back to best-by-download-count.
Callers should pass the title whenever they have it.

Language awareness: `get()` accepts an optional `language` (ISO 639-1, e.g.
a transcript's detected language), tried first, then `RefSubsConfig.languages`
(deduped). Each language is tried end-to-end (cache, then providers) before
the next, so a cached fallback-language file never pre-empts fetching the
preferred language.

Cache: `<cache>/v3/<maparr episode id>/<lang>/<sha256 of content, 16 hex>.srt`;
lookup serves the first file in the directory. Earlier generations (`v1`,
`v2`, SxxEyy-keyed and unverified) are never read. Manual drop-ins are
`<manual_dir>/<tvdb series id>/SxxEyy[.lang].srt` -- operators write them by
hand, so they stay tvdb-numbered (from the maparr documents' `alt.tvdb`) and
are exempt from verification: the operator vouches for them.

Never raises to callers on a provider failure (network, auth, quota, no
links, no verified result): it is logged and yields `None` so dependent
plugins abstain instead of crashing.
"""

from __future__ import annotations

import asyncio
import datetime
import difflib
import hashlib
import json
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Any

import httpx

from . import __version__
from .config import RefSubsConfig
from .maparr import MaparrError

logger = logging.getLogger(__name__)

OPENSUBTITLES_BASE_URL = "https://api.opensubtitles.com/api/v1"
GESTDOWN_BASE_URL = "https://api.gestdown.info"
# Provider name in `RefSubsConfig.providers` -> key under the episode
# document's `resources.subtitles`. maparr files gestdown's links under
# `addic7ed` (the site gestdown proxies).
LINK_KEY = {"gestdown": "addic7ed", "opensubtitles": "opensubtitles"}

# OpenSubtitles' gateway (kong) 403s requests with no identifying
# User-Agent (`kong-user-agent-block`) -- sent on every request, including
# the off-API CDN link fetch.
USER_AGENT = f"Impostarr/{__version__} (github.com/jhogendorn/impostarr)"


def _title_tokens(text: str) -> list[str]:
    """Lowercased alphanumeric tokens, so 'Delorean Story-An' matches
    'American.Dad.S05E16.Delorean.Story-An.DVDRip' regardless of the
    separator/punctuation style a release name uses."""
    return re.findall(r"[a-z0-9]+", text.lower())


def _titles_match(a: str, b: str) -> bool:
    """Same episode title, tolerating one-letter spelling drift between
    TVDB and addic7ed ('Choosey'/'Choosy', '1600 Candles'/'1600 Candle').
    Joined tokens, not token runs: addic7ed titles drop punctuation that
    other databases split on ("Delorean StoryAn" vs "Story-An"). Digits must
    agree exactly so 'Part 1' never matches 'Part 2'."""
    ja, jb = "".join(_title_tokens(a)), "".join(_title_tokens(b))
    if ja == jb:
        return bool(ja)
    return re.findall(r"\d+", ja) == re.findall(r"\d+", jb) and difflib.SequenceMatcher(None, ja, jb).ratio() >= 0.9


def _contains_tokens(haystack: list[str], needle: list[str]) -> bool:
    """True when `needle` appears as a contiguous token run in `haystack`.
    Contiguity (not subset) keeps short generic titles from matching on
    scattered coincidental words."""
    if not needle or len(needle) > len(haystack):
        return False
    n = len(needle)
    return any(haystack[i : i + n] == needle for i in range(len(haystack) - n + 1))


class RefSubService:
    """Fetches a reference subtitle for one episode, caching it on disk.

    `http` is an injected `httpx.AsyncClient` (no base_url assumed — full
    URLs are used throughout, since download links point off-API to a CDN).
    The OpenSubtitles JWT is cached in-memory for this instance's lifetime
    and refreshed once on a 401.
    """

    def __init__(self, cfg: RefSubsConfig, http: httpx.AsyncClient, maparr: Any) -> None:
        self.cfg = cfg
        self.http = http
        # `impostarr.maparr.MaparrClient`; typed `Any` rather than the
        # concrete class so a test can hand in any object with the same
        # method names (`MaparrError` is imported for the except clauses
        # below, which is the module's only real edge into maparr).
        self.maparr = maparr
        self._token: str | None = None
        # Guards check-and-reserve of the daily quota so two concurrent
        # get() calls near the limit can't both pass the check before
        # either increments (the check-then-network-then-increment window
        # otherwise spans several awaits).
        self._quota_lock = asyncio.Lock()
        # Single-flights login acquisition: whisper-subs gathers up to ~7
        # get() calls concurrently, each of which would otherwise see
        # `_token is None` and independently POST /login, tripping
        # OpenSubtitles' 1 req/sec per IP login rate limit.
        self._login_lock = asyncio.Lock()
        # Paces every OpenSubtitles API call (login, search, download) so
        # concurrent get() callers queue instead of stampeding -- serializes
        # (only one call in flight at a time) AND enforces a minimum gap
        # between successive call starts. The CDN link fetch in _save() is
        # NOT paced through this: it's a different host, not subject to
        # OpenSubtitles' API rate limit.
        self._pacing_lock = asyncio.Lock()
        self._last_request_at: float | None = None

    def _language_order(self, language: str | None) -> list[str]:
        """`language` first (if given), then `cfg.languages`, deduped
        while preserving order."""
        ordered = [language] if language else []
        for lang in self.cfg.languages:
            if lang not in ordered:
                ordered.append(lang)
        return ordered

    @staticmethod
    def _srt_name(season: int, episode: int, language: str | None = None) -> str:
        base = f"S{season:02d}E{episode:02d}"
        return f"{base}.{language}.srt" if language else f"{base}.srt"

    def _manual_path(self, tvdb_id: Any, season: int, episode: int, langs: list[str]) -> Path | None:
        if not self.cfg.manual_dir:
            return None
        manual_dir = Path(self.cfg.manual_dir) / str(tvdb_id)
        for lang in langs:
            path = manual_dir / self._srt_name(season, episode, lang)
            if path.exists():
                return path
        # Legacy unsuffixed name, predating language awareness.
        legacy_path = manual_dir / self._srt_name(season, episode)
        if legacy_path.exists():
            return legacy_path
        return None

    def quota_status(self) -> dict[str, int] | None:
        """Current daily OpenSubtitles quota usage, for surfacing in
        `GET /status` (`refsubs_quota`). `None` when no `cache_dir` is
        configured -- quota tracking has nowhere to persist its counter in
        that case (see `get()`)."""
        if not self.cfg.cache_dir:
            return None
        data = self._load_quota(Path(self.cfg.cache_dir))
        return {"used": data.get("count", 0), "limit": self.cfg.daily_quota}

    async def _manual_hit(
        self, doc: dict[str, Any], langs: list[str]
    ) -> Path | None:
        """Manual drop-ins are keyed by the show's tvdb id and the episode's
        tvdb numbers, both read off maparr's documents; without either there
        is nothing to look up (not an error: providers may still serve it)."""
        if not self.cfg.manual_dir:
            return None
        ep_tvdb = (doc.get("alt") or {}).get("tvdb") or {}
        season, episode = ep_tvdb.get("season"), ep_tvdb.get("episode")
        if season is None or episode is None:
            return None
        try:
            show = await self.maparr.show(doc.get("show"))
        except MaparrError:
            logger.exception("maparr lookup failed for show %s", doc.get("show"))
            return None
        tvdb_id = (((show or {}).get("alt") or {}).get("tvdb") or {}).get("id")
        if not tvdb_id:
            return None
        return self._manual_path(tvdb_id, season, episode, langs)

    async def get(
        self,
        episode_id: int,
        language: str | None = None,
        episode_title: str | None = None,
        series_episode_titles: list[str] | None = None,
        spend_quota: bool = True,
    ) -> Path | None:
        """`episode_id` is a maparr episode id. `episode_title` verifies a
        result and `series_episode_titles` (every title in the series) is
        what lets OpenSubtitles recognise results naming a *different*
        episode (module docstring). `spend_quota=False` skips the
        daily-quota provider (OpenSubtitles), for speculative lookups."""
        try:
            doc = await self.maparr.episode(episode_id)
        except MaparrError:
            logger.exception("maparr lookup failed for episode %s", episode_id)
            return None
        if doc is None:
            logger.warning("maparr has no episode %s, cannot fetch reference subtitle", episode_id)
            return None

        langs = self._language_order(language)

        manual_hit = await self._manual_hit(doc, langs)
        if manual_hit is not None:
            return manual_hit

        if not self.cfg.cache_dir:
            logger.warning("no cache_dir configured, cannot fetch reference subtitles")
            return None
        cache_dir = Path(self.cfg.cache_dir)
        links = (doc.get("resources") or {}).get("subtitles") or {}

        # Titles that identify a different episode than the requested one --
        # a search result naming any of these is certainly the wrong episode.
        other_titles = [t for t in (series_episode_titles or []) if t and t != episode_title]

        for lang in langs:
            directory = cache_dir / "v3" / str(episode_id) / lang
            cached = next(iter(sorted(directory.glob("*.srt"))), None)
            if cached is not None:
                return cached
            for provider in self.cfg.providers:
                if provider not in LINK_KEY:
                    logger.warning("unknown refsubs provider %r ignored", provider)
                    continue
                if provider == "opensubtitles" and not spend_quota:
                    continue
                for link in links.get(LINK_KEY[provider]) or []:
                    if link.get("language") != lang or not link.get("url"):
                        continue
                    try:
                        if provider == "gestdown":
                            result = await self._from_gestdown(
                                link["url"], directory, episode_title
                            )
                        else:
                            result = await self._from_opensubtitles(
                                link["url"], directory, cache_dir, episode_title, other_titles
                            )
                    except Exception:
                        logger.exception("reference subtitle fetch failed: %s", link["url"])
                        continue
                    if result is not None:
                        return result
        logger.info("no verified reference subtitle for maparr episode %s", episode_id)
        return None

    # -- gestdown -------------------------------------------------------

    async def _from_gestdown(
        self, url: str, directory: Path, episode_title: str | None
    ) -> Path | None:
        try:
            response = await self.http.get(url, headers={"User-Agent": USER_AGENT})
        except httpx.HTTPError:
            logger.exception("gestdown request failed: %s", url)
            return None
        if response.status_code >= 400:
            logger.warning("gestdown request failed: %s -> %s", url, response.status_code)
            return None
        payload = response.json()
        title = ((payload.get("episode") or {}).get("title") or "").strip()
        if not title or title == "N/A":
            logger.info("gestdown answered an untitled position, skipping: %s", url)
            return None
        if episode_title and not _titles_match(title, episode_title):
            logger.info("gestdown title %r is not %r, skipping: %s", title, episode_title, url)
            return None
        for subtitle in payload.get("matchingSubtitles") or []:
            if subtitle.get("completed") and subtitle.get("downloadUri"):
                content = await self._fetch_bytes(GESTDOWN_BASE_URL + subtitle["downloadUri"])
                return None if content is None else self._store(content, directory)
        logger.info("gestdown has no completed subtitle: %s", url)
        return None

    # -- OpenSubtitles --------------------------------------------------

    async def _from_opensubtitles(
        self,
        url: str,
        directory: Path,
        cache_dir: Path,
        episode_title: str | None,
        other_titles: list[str],
    ) -> Path | None:
        if not (self.cfg.api_key and self.cfg.username and self.cfg.password):
            logger.debug("opensubtitles credentials not configured, skipping %s", url)
            return None
        if not await self._reserve_quota(cache_dir):
            logger.info("reference subtitle daily quota exhausted, skipping API fetch")
            return None

        # Reservation is provisional until /download actually succeeds
        # (the point OpenSubtitles debits its own remote quota) -- released
        # below if the chain fails before that point, so a search miss or
        # transient error doesn't burn a real quota unit.
        committed = False
        try:
            file_id = await self._search_query(url, episode_title, other_titles)
            if file_id is None:
                return None
            link = await self._download(file_id)
            if link is None:
                return None
            committed = True
            content = await self._fetch_bytes(link)
            return None if content is None else self._store(content, directory)
        finally:
            if not committed:
                await self._release_quota(cache_dir)

    # -- quota --------------------------------------------------------

    def _quota_path(self, cache_dir: Path) -> Path:
        return cache_dir / "quota.json"

    def _load_quota(self, cache_dir: Path) -> dict[str, Any]:
        today = datetime.datetime.now(datetime.UTC).date().isoformat()
        path = self._quota_path(cache_dir)
        data: dict[str, Any] = {}
        if path.exists():
            try:
                data = json.loads(path.read_text())
            except (json.JSONDecodeError, OSError):
                data = {}
        if data.get("date") != today:
            data = {"date": today, "count": 0}
        return data

    def _write_quota(self, cache_dir: Path, data: dict[str, Any]) -> None:
        path = self._quota_path(cache_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))

    async def _reserve_quota(self, cache_dir: Path) -> bool:
        """Atomically check-and-increment; False without writing if at quota."""
        async with self._quota_lock:
            data = self._load_quota(cache_dir)
            if data["count"] >= self.cfg.daily_quota:
                return False
            data["count"] += 1
            self._write_quota(cache_dir, data)
            return True

    async def _release_quota(self, cache_dir: Path) -> None:
        """Roll back a reservation that didn't reach a real remote download."""
        async with self._quota_lock:
            data = self._load_quota(cache_dir)
            data["count"] = max(0, data["count"] - 1)
            self._write_quota(cache_dir, data)

    # -- OpenSubtitles API ----------------------------------------------

    def _headers(self) -> dict[str, str]:
        headers = {"Api-Key": self.cfg.api_key or "", "User-Agent": USER_AGENT}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    async def _paced_request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """Issues one OpenSubtitles API request, serialized against every
        other call through `_pacing_lock` and spaced at least
        `min_request_interval_s` after the previous call's start. Held for
        the full request duration, so calls queued behind it never overlap
        in flight either. May raise `httpx.HTTPError`; callers already
        catch that around each call site."""
        async with self._pacing_lock:
            loop = asyncio.get_running_loop()
            if self._last_request_at is not None:
                wait = self.cfg.min_request_interval_s - (loop.time() - self._last_request_at)
                if wait > 0:
                    await asyncio.sleep(wait)
            self._last_request_at = loop.time()
            return await self.http.request(method, url, **kwargs)

    async def _login(self) -> str | None:
        """POST /login, retrying once (after a >=1.1s backoff) on a 429
        (`Login rate limit exceeded: 1 req/sec per IP`). Gives up cleanly
        (returns None) if the retry also 429s."""
        for attempt in range(2):
            try:
                response = await self._paced_request(
                    "POST",
                    f"{OPENSUBTITLES_BASE_URL}/login",
                    json={"username": self.cfg.username, "password": self.cfg.password},
                    headers={"Api-Key": self.cfg.api_key or "", "User-Agent": USER_AGENT},
                )
            except httpx.HTTPError:
                logger.exception("opensubtitles login request failed")
                return None
            if response.status_code == 429:
                if attempt == 0:
                    logger.warning("opensubtitles login rate-limited, backing off and retrying once")
                    await asyncio.sleep(1.1)
                    continue
                logger.warning("opensubtitles login rate-limited on retry, giving up")
                return None
            if response.status_code >= 400:
                logger.warning(
                    "opensubtitles login failed: %s %s", response.status_code, response.text
                )
                return None
            token = response.json().get("token")
            self._token = token
            return token
        return None

    async def _ensure_login(self) -> bool:
        """Single-flights login acquisition: concurrent callers wait on the
        same lock and re-check `_token` after acquiring it, so only one of
        them actually performs the login."""
        if self._token is not None:
            return True
        async with self._login_lock:
            if self._token is not None:
                return True
            return await self._login() is not None

    async def _authed_request(
        self, method: str, url: str, **kwargs: Any
    ) -> httpx.Response | None:
        """Issue an authenticated request, logging in first if needed and
        retrying once (with a fresh login) on a 401. Also retries once
        (after a 2s backoff) on a 429 from search/download -- concurrent
        get() callers used to stampede these endpoints with no pacing at
        all, producing exactly this in production."""
        if not await self._ensure_login():
            return None

        for attempt in range(2):
            try:
                response = await self._paced_request(method, url, headers=self._headers(), **kwargs)
            except httpx.HTTPError:
                logger.exception("opensubtitles request failed: %s %s", method, url)
                return None

            if response.status_code == 401:
                if await self._login() is None:
                    return None
                try:
                    response = await self._paced_request(method, url, headers=self._headers(), **kwargs)
                except httpx.HTTPError:
                    logger.exception("opensubtitles request failed after re-login: %s %s", method, url)
                    return None

            if response.status_code == 429:
                if attempt == 0:
                    logger.warning(
                        "opensubtitles request rate-limited, backing off and retrying once: %s %s",
                        method,
                        url,
                    )
                    await asyncio.sleep(2.0)
                    continue
                logger.warning("opensubtitles request rate-limited on retry, giving up: %s %s", method, url)
                return None

            if response.status_code >= 400:
                logger.warning(
                    "opensubtitles request failed: %s %s -> %s", method, url, response.status_code
                )
                return None
            return response
        return None

    async def _search_query(
        self, url: str, episode_title: str | None, other_titles: list[str]
    ) -> int | None:
        """GETs one maparr-supplied `/subtitles` search link. Params are
        re-sent in alphabetical key order -- OpenSubtitles treats that as
        canonical and 301s anything else (handled by the client's
        `follow_redirects=True`, but sending canonical order avoids the
        redirect round-trip).

        Selection verifies each result's episode identity against its
        release string + file_name (module docstring: `feature_details`
        reflects the bucket the upload was *claimed* into, so it cannot
        verify anything). With an `episode_title`: best-by-download-count
        among title-verified results only; without one: legacy
        best-by-download-count over everything."""
        parsed = httpx.URL(url)
        response = await self._authed_request(
            "GET",
            str(parsed.copy_with(query=None)),
            params=dict(sorted(parsed.params.items())),
        )
        if response is None:
            return None

        expected = _title_tokens(episode_title) if episode_title else None
        others = [_title_tokens(t) for t in other_titles]

        best_file_id = None
        best_download_count = -1
        rejected = unknown = 0
        for item in response.json().get("data", []):
            attributes = item.get("attributes", {})
            files = attributes.get("files") or []
            if not files:
                continue
            if expected is not None:
                text = _title_tokens(
                    f"{attributes.get('release') or ''} {files[0].get('file_name') or ''}"
                )
                if not _contains_tokens(text, expected):
                    if any(_contains_tokens(text, o) for o in others):
                        rejected += 1
                    else:
                        unknown += 1
                    continue
            download_count = attributes.get("download_count", 0)
            if download_count > best_download_count:
                best_download_count = download_count
                best_file_id = files[0].get("file_id")

        if best_file_id is None and (rejected or unknown):
            logger.warning(
                "no title-verified subtitle for %r among %d results "
                "(%d name a different episode, %d name none) -- refusing to serve an "
                "unverified reference",
                episode_title,
                rejected + unknown,
                rejected,
                unknown,
            )
        return best_file_id

    async def _download(self, file_id: int) -> str | None:
        response = await self._authed_request(
            "POST", f"{OPENSUBTITLES_BASE_URL}/download", json={"file_id": file_id}
        )
        if response is None:
            return None
        link = response.json().get("link")
        if not link:
            logger.warning("opensubtitles download response missing link")
            return None
        return link

    async def _fetch_bytes(self, link: str) -> bytes | None:
        try:
            response = await self.http.get(link, headers={"User-Agent": USER_AGENT})
        except httpx.HTTPError:
            logger.exception("failed to fetch reference subtitle link: %s", link)
            return None
        if response.status_code >= 400:
            logger.warning("failed to fetch reference subtitle link: %s -> %s", link, response.status_code)
            return None
        return response.content

    @staticmethod
    def _store(content: bytes, directory: Path) -> Path:
        path = directory / f"{hashlib.sha256(content).hexdigest()[:16]}.srt"
        directory.mkdir(parents=True, exist_ok=True)
        # Write to a temp file in the same directory then rename, so a
        # concurrent reader (or a crash mid-write) never observes a
        # partially-written subtitle at the final cache path.
        fd, tmp_name = tempfile.mkstemp(dir=directory, prefix=f".{path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as tmp_file:
                tmp_file.write(content)
            os.replace(tmp_name, path)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise
        return path
