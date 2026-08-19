"""The court engine: a tree of expert/judge nodes over the NodeReport contract.

See `docs/specs/2026-08-19-court-design.md` ("Courts: composable
identification design") for the normative design.
"""

from .document import CourtDocument, CourtDocumentError, CourtNode, parse_court_document
from .pooling import dedupe_candidates
from .report import CandidateScore, NodeReport, NodeStats, NodeStatus

__all__ = [
    "CandidateScore",
    "CourtDocument",
    "CourtDocumentError",
    "CourtNode",
    "NodeReport",
    "NodeStats",
    "NodeStatus",
    "dedupe_candidates",
    "parse_court_document",
]
