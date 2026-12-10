"""Input formats for the evaluate harness: expectations and the batch
answers file. No I/O beyond `load_answers` reading its YAML and
`resolve_expectation` querying maparr.

An expectation names episodes one of two ways: `maparr:26` / `maparr:26+27`
(the maparr episode ids themselves), or `<system>:SxxEyy` /
`<system>:SxxEyy-Ezz` -- numbers that only mean something under the
`alt.<system>` numbering of a maparr episode document, so a bare `SxxEyy`
is refused. `declared` (a self-reported number) and any system not in
`NUMBER_SYSTEMS` are "unresolvable source".

`resolve_expectation` is the only conversion: it asks maparr
(`find_episodes` over `alt.<system>.season/episode`, scoped to the claimed
file's show) which episode document carries each number. Resolution is
all-or-nothing -- a number matching zero or several documents fails the
whole expectation -- and the ids it returns are maparr ids, the same space
as `verdicts.claimed_episode_ids` and the court's candidate keys.

`load_answers` reads the batch answers file: a `files:` list of
`{path, expect}` pairs. It carries truth only -- no Sonarr endpoints or
credentials, which live in `--config` alone.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from ..maparr import MaparrClient

# The maparr `alt` systems that carry season/episode numbers.
NUMBER_SYSTEMS = frozenset({"tvdb", "tvmaze", "scene", "addic7ed"})

# The tuple part after "system:" -- "S05E18" or "S05E01-E02". The S/E
# letters are case-insensitive; the system name stays case-sensitive.
_TUPLE_PATTERN = re.compile(
    r"^S(?P<season>\d+)E(?P<ep1>\d+)(?:-E(?P<ep2>\d+))?$", re.IGNORECASE
)
_IDS_PATTERN = re.compile(r"^\d+(?:\+\d+)*$")


@dataclass(frozen=True)
class Expectation:
    """`system == "maparr"`: `ids` are the episode ids. Any other system:
    `season` and `episodes` are `alt.<system>` numbers, resolved by
    `resolve_expectation`."""

    system: str
    ids: tuple[int, ...] = ()
    season: int | None = None
    episodes: tuple[int, ...] = ()


@dataclass(frozen=True)
class AnswerEntry:
    """One row of a batch answers file: a local file path and the
    expectation it's labeled with."""

    path: Path
    expect: Expectation


def parse_expectation(text: str) -> Expectation:
    """Parse `maparr:26+27`, `<system>:SxxEyy` or `<system>:SxxEyy-Ezz`.

    Raises `ValueError` naming the rule violated: no `:` (a bare `SxxEyy`
    is a claim with no numbering system), a malformed tuple (checked before
    the system, so `tvmaze:garbage` reports the tuple), a descending
    range, or an unresolvable source (`declared`, or any system outside
    `NUMBER_SYSTEMS`)."""
    if ":" not in text:
        raise ValueError(
            f"{text!r} has no source: a bare SxxEyy is a claim, not a key -- use "
            "'system:SxxEyy', e.g. 'tvdb:S05E18', or 'maparr:<episode id>'"
        )

    system, _, rest = text.partition(":")
    if system == "maparr":
        if _IDS_PATTERN.match(rest) is None:
            raise ValueError(
                f"{text!r} is not a valid maparr expectation -- expected "
                "'maparr:26' or 'maparr:26+27'"
            )
        return Expectation(system="maparr", ids=tuple(int(i) for i in rest.split("+")))

    match = _TUPLE_PATTERN.match(rest)
    if match is None:
        raise ValueError(
            f"{text!r} is not a valid expectation tuple -- expected "
            "'system:SxxEyy' or 'system:SxxEyy-Ezz'"
        )
    ep1 = int(match.group("ep1"))
    ep2 = match.group("ep2")
    if ep2 is not None and int(ep2) < ep1:
        raise ValueError(
            f"{text!r} is a descending range (E{ep2} before E{ep1}) -- "
            "the end episode must not be before the start"
        )
    if system not in NUMBER_SYSTEMS:
        raise ValueError(f"unresolvable source {system!r}")

    episodes = (ep1,) if ep2 is None else tuple(range(ep1, int(ep2) + 1))
    return Expectation(system=system, season=int(match.group("season")), episodes=episodes)


async def resolve_expectation(
    exp: Expectation, maparr: MaparrClient, show_id: int
) -> frozenset[int]:
    """Resolve `exp` to the maparr episode ids it names, within the maparr
    show `show_id`. `maparr:` expectations are the ids themselves. Raises
    `ValueError` unless every number matches exactly one document."""
    if exp.system == "maparr":
        return frozenset(exp.ids)

    episode_ids: set[int] = set()
    for epnum in exp.episodes:
        query = {"alt": {exp.system: {"season": exp.season, "episode": epnum}}}
        docs = await maparr.find_episodes(query, show_id=show_id)
        if len(docs) != 1:
            raise ValueError(
                f"expectation {exp.system}:S{exp.season:02d}E{epnum:02d} does not resolve: "
                f"{len(docs)} maparr episodes match in show {show_id}"
            )
        episode_ids.add(docs[0]["id"])
    return frozenset(episode_ids)


def load_answers(path: Path) -> list[AnswerEntry]:
    """Load a batch answers YAML file (`files: [{path, expect}, ...]`,
    spec's "Answers file" section). A malformed row (missing `path`/`expect`,
    a non-mapping row, an unparseable `expect`) raises `ValueError` naming
    the answers-file path and the row's index, rather than a bare
    `KeyError`/`TypeError` with no indication of which row or file."""
    data = yaml.safe_load(path.read_text())
    if isinstance(data, dict) and isinstance(data.get("files"), list):
        entries = []
        for i, entry in enumerate(data["files"]):
            try:
                entries.append(
                    AnswerEntry(
                        path=Path(entry["path"]), expect=parse_expectation(entry["expect"])
                    )
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"{path}: files[{i}]: {exc}") from exc
        return entries
    raise ValueError(f"{path}: expected a YAML mapping with a top-level 'files:' list")
