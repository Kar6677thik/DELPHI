"""The Scout's facade for the api (docs/04 §4.1 rule 3)."""

from __future__ import annotations

from delphi.scout.drafts import (
    EDITABLE,
    DraftInvalidError,
    DraftPatch,
    DraftSpec,
    DraftStatus,
    backtest_is_stale,
    backtest_target,
    candidate_kb,
    edit_draft,
    get_draft,
    list_drafts,
    promote_draft,
    rebase_draft,
    reject_draft,
    shadow_draft,
    stored_spec,
    validate_draft,
)
from delphi.scout.queue import (
    QueueCursor,
    QueueItem,
    SubjectType,
    count_queue_items,
    dismiss,
    queue_item,
    queue_items,
)
from delphi.scout.run import run_scout
from delphi.scout.tables import scout_clusters, typology_drafts

__all__ = [
    "EDITABLE",
    "DraftInvalidError",
    "DraftPatch",
    "DraftSpec",
    "DraftStatus",
    "QueueCursor",
    "QueueItem",
    "SubjectType",
    "backtest_is_stale",
    "backtest_target",
    "candidate_kb",
    "count_queue_items",
    "dismiss",
    "edit_draft",
    "get_draft",
    "list_drafts",
    "promote_draft",
    "queue_item",
    "queue_items",
    "rebase_draft",
    "reject_draft",
    "run_scout",
    "scout_clusters",
    "shadow_draft",
    "stored_spec",
    "typology_drafts",
    "validate_draft",
]
