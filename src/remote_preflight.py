"""Pure admission checks for a future private, manually approved sync.

This module deliberately performs no Git, network, filesystem, or account action.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone


@dataclass(frozen=True)
class RunContext:
    event: str
    repository: str
    repository_id: str
    visibility: str
    default_branch: str
    ref: str
    actor: str
    approved_repository: str
    approved_repository_id: str
    approved_actor: str
    sync_enabled: bool
    approval_expires_at: str
    billing_confirmed: bool
    payment_method_absent: bool
    included_minutes_sufficient: bool


def validate_manual_run(context: RunContext, *, now: datetime | None = None) -> None:
    """Reject unless every supplied owner-approved precondition is satisfied.

    This validates claims supplied by a future trusted supervisor. It cannot prove
    GitHub billing, repository visibility, permissions, or simultaneous settings.
    """
    flags = (context.sync_enabled, context.billing_confirmed,
             context.payment_method_absent, context.included_minutes_sufficient)
    if any(type(flag) is not bool for flag in flags):
        raise ValueError("approval_flag_invalid")
    if context.event != "workflow_dispatch":
        raise ValueError("event_denied")
    if (not context.approved_repository or context.repository != context.approved_repository
            or not context.repository_id
            or context.repository_id != context.approved_repository_id):
        raise ValueError("repository_denied")
    if context.visibility != "private":
        raise ValueError("visibility_denied")
    if (not context.default_branch or context.ref != f"refs/heads/{context.default_branch}"):
        raise ValueError("ref_denied")
    if not context.approved_actor or context.actor != context.approved_actor:
        raise ValueError("actor_denied")
    if not context.sync_enabled:
        raise ValueError("sync_disabled")
    if not (context.billing_confirmed and context.payment_method_absent
            and context.included_minutes_sufficient):
        raise ValueError("billing_unconfirmed")
    try:
        expiry = datetime.fromisoformat(context.approval_expires_at.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        raise ValueError("approval_expiry_invalid") from None
    if expiry.tzinfo is None:
        raise ValueError("approval_expiry_invalid")
    instant = now or datetime.now(timezone.utc)
    if instant.tzinfo is None or expiry <= instant:
        raise ValueError("approval_expired")


def validate_remote_result(result: str) -> str:
    """Return a stable result category; unknown push outcome is never success."""
    if result == "push_confirmed_and_head_matched":
        return "remote_sync_success"
    if result in {"push_rejected", "head_mismatch", "non_fast_forward"}:
        return "remote_sync_failed"
    if result in {"push_response_lost", "unknown"}:
        return "remote_status_unknown"
    raise ValueError("remote_result_invalid")
