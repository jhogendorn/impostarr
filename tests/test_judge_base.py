from __future__ import annotations

from collections.abc import Sequence

from pydantic import BaseModel

from impostarr.dag import NodeReport
from impostarr.plugins import ChildHandle, JudgePlugin


class _FakeConfig(BaseModel):
    threshold: float = 0.5


class _FakeChildHandle:
    """Minimal stand-in for the executor's real handle implementation."""

    def __init__(self, label: str | None, plugin: str, kind: str, report: NodeReport) -> None:
        self.label = label
        self.plugin = plugin
        self.kind = kind
        self._report = report

    async def evaluate(self) -> NodeReport:
        return self._report


class _FakeJudge(JudgePlugin):
    name = "fake-judge"
    version = "1.0.0"
    pure = True
    order_sensitive = False
    config_model = _FakeConfig

    async def weigh(self, children: Sequence[ChildHandle], config: BaseModel) -> NodeReport:
        return NodeReport(
            node_path="court[0]",
            plugin=self.name,
            kind="judge",
            status="ok" if children else "abstain",
            reason=None if children else "no children",
        )


def test_child_handle_is_structural_protocol():
    # A plain object that merely has the right shape satisfies ChildHandle
    # without inheriting from it -- that's the point of a Protocol.
    handle = _FakeChildHandle(
        label="whisper",
        plugin="whisper-subs",
        kind="expert",
        report=NodeReport(
            node_path="court[0].hears[0]",
            plugin="whisper-subs",
            kind="expert",
            status="abstain",
            reason="no audio",
        ),
    )
    assert isinstance(handle, ChildHandle)


def test_judge_plugin_exposes_metadata():
    judge = _FakeJudge()
    assert judge.name == "fake-judge"
    assert judge.version == "1.0.0"
    assert judge.pure is True
    assert judge.order_sensitive is False
    assert judge.config_model is _FakeConfig


async def test_weigh_returns_node_report():
    judge = _FakeJudge()
    handle = _FakeChildHandle(
        label=None,
        plugin="whisper-subs",
        kind="expert",
        report=NodeReport(
            node_path="court[0].hears[0]",
            plugin="whisper-subs",
            kind="expert",
            status="ok",
            candidates=[],
        ),
    )
    report = await judge.weigh([handle], _FakeConfig())
    assert isinstance(report, NodeReport)
    assert report.status == "ok"
    assert report.kind == "judge"


async def test_weigh_with_no_children_abstains():
    judge = _FakeJudge()
    report = await judge.weigh([], _FakeConfig())
    assert report.status == "abstain"
    assert report.reason == "no children"
