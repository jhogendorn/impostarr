"""Failure-path and discovery tests for `load_judges`, mirroring
`tests/plugins/test_loader.py`'s coverage of `load_plugins` for the sibling
`impostarr.experts` group.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from impostarr.dag import NodeReport
from impostarr.plugins import ChildHandle, JudgePlugin, loader
from impostarr.plugins.loader import JUDGE_ENTRY_POINT_GROUP


@dataclass
class FakeEntryPoint:
    name: str
    _target: Any

    def load(self) -> Any:
        if isinstance(self._target, Exception):
            raise self._target
        return self._target


class FakeJudgeConfig(BaseModel):
    threshold: float = 0.5


class FakeJudge(JudgePlugin):
    name = "fake-judge"
    version = "1.0.0"
    pure = True
    order_sensitive = False
    config_model = FakeJudgeConfig

    async def weigh(self, children: Sequence[ChildHandle], config: BaseModel) -> NodeReport:
        del config
        return NodeReport(
            node_path="court[0]",
            plugin=self.name,
            kind="judge",
            status="ok" if children else "abstain",
            reason=None if children else "no children",
        )


class BrokenFakeJudge:
    """Not a real judge -- simulates an entry point whose class raises on
    construction (e.g. a missing third-party dependency)."""

    def __init__(self) -> None:
        raise ImportError("simulated missing dependency")


class NotAJudge:
    """Instantiates fine but isn't a `JudgePlugin`."""

    name = "not-a-judge"
    version = "0.0.0"


def _patch_entry_points(monkeypatch, entry_points: list[FakeEntryPoint]) -> None:
    monkeypatch.setattr(loader, "entry_points", lambda group=None: entry_points)


def test_load_judges_discovers_via_entry_point(monkeypatch):
    _patch_entry_points(monkeypatch, [FakeEntryPoint("fake-judge", FakeJudge)])

    loaded = loader.load_judges()

    assert len(loaded) == 1
    assert isinstance(loaded["fake-judge"], FakeJudge)


def test_load_judges_survives_entry_point_load_error(monkeypatch, caplog):
    _patch_entry_points(
        monkeypatch,
        [
            FakeEntryPoint("broken", ImportError("no such module")),
            FakeEntryPoint("fake-judge", FakeJudge),
        ],
    )

    with caplog.at_level(logging.ERROR, logger="impostarr.plugins.loader"):
        loaded = loader.load_judges()

    assert len(loaded) == 1
    assert isinstance(loaded["fake-judge"], FakeJudge)
    assert any("broken" in record.message for record in caplog.records)


def test_load_judges_survives_instantiation_error(monkeypatch, caplog):
    _patch_entry_points(
        monkeypatch,
        [
            FakeEntryPoint("broken", BrokenFakeJudge),
            FakeEntryPoint("fake-judge", FakeJudge),
        ],
    )

    with caplog.at_level(logging.ERROR, logger="impostarr.plugins.loader"):
        loaded = loader.load_judges()

    assert len(loaded) == 1
    assert isinstance(loaded["fake-judge"], FakeJudge)


def test_load_judges_skips_non_judge_plugin_instance(monkeypatch, caplog):
    _patch_entry_points(monkeypatch, [FakeEntryPoint("wrong-type", NotAJudge)])

    with caplog.at_level(logging.ERROR, logger="impostarr.plugins.loader"):
        loaded = loader.load_judges()

    assert loaded == {}
    assert any("wrong-type" in record.message for record in caplog.records)


def test_load_judges_empty_when_no_entry_points(monkeypatch):
    _patch_entry_points(monkeypatch, [])

    loaded = loader.load_judges()

    assert loaded == {}


def test_judge_entry_point_group_name():
    assert JUDGE_ENTRY_POINT_GROUP == "impostarr.judges"
