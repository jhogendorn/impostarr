"""`fallback` judge: first `ok` child wins, verbatim.

One algorithm: evaluate children strictly in order; the first one whose
report status is `"ok"` becomes fallback's own report (candidates, reason,
stats copied through unchanged, only `plugin`/`kind` re-labelled as
fallback's own) and evaluation stops there. Later children are left
unevaluated (the executor stamps them `skipped`). `order_sensitive = True`,
`pure = False`: leaving children unheard once a winner is found is the
entire point of this judge (e.g. "try the cheap heuristic first, only fall
through to the paid expert if it abstains/errors").

If no child is ever `ok` (every child abstains or errors, so all of them get
evaluated looking for a winner), the shared "no ok children" rule applies:
`abstain`, with all evaluated reports preserved in `children`.

No config: the brief's spec for this judge names no tunable field, and
there is nothing to tune -- "first ok wins" has no parameters.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from pydantic import BaseModel

from impostarr.dag import NodeReport
from impostarr.plugins import ChildHandle, JudgeContext, JudgePlugin

logger = logging.getLogger(__name__)


class FallbackConfig(BaseModel):
    pass


class FallbackJudge(JudgePlugin):
    name = "fallback"
    version = "1.0.0"
    pure = False
    order_sensitive = True
    config_model = FallbackConfig

    async def weigh(
        self, children: Sequence[ChildHandle], config: BaseModel, ctx: JudgeContext
    ) -> NodeReport:
        assert isinstance(config, FallbackConfig)
        heard: list[NodeReport] = []
        try:
            if not children:
                return NodeReport(
                    node_path="", plugin=self.name, kind="judge", status="abstain",
                    reason="no children",
                )

            winner: NodeReport | None = None
            for handle in children:
                report = await handle.evaluate()
                heard.append(report)
                if report.status == "ok":
                    winner = report
                    break

            if winner is None:
                return NodeReport(
                    node_path="", plugin=self.name, kind="judge", status="abstain",
                    reason=f"no ok child among {len(heard)} heard", children=heard,
                )

            return NodeReport(
                node_path="", plugin=self.name, kind="judge", status="ok",
                candidates=winner.candidates, reason=winner.reason, children=heard,
                stats=winner.stats,
            )
        except Exception as exc:
            logger.exception("fallback judge failed")
            return NodeReport(
                node_path="", plugin=self.name, kind="judge", status="error",
                reason=f"fallback judge failed: {exc}", children=heard,
            )
