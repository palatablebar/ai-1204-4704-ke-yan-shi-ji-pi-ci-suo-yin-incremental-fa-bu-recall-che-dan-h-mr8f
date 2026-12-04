"""M2 增量倒排段构建模块公开门面。"""

from __future__ import annotations

from .contracts import (
    DeltaBuildSummary,
    IndexedReagentDocument,
    InvertedDeltaSegment,
    PostingEntry,
)
from .service import InvertedDeltaService

__all__ = [
    "DeltaBuildSummary",
    "IndexedReagentDocument",
    "InvertedDeltaSegment",
    "InvertedDeltaService",
    "PostingEntry",
]
