"""Shared PAYG standard-shape application (no expiry + 300 GiB soft cap).

When an account transitions into PAYG — standalone (update_billing), joining a
PAYG group or leaving a prepay group (update_relationship), or group-wide
(update_group) — any leftover prepay expire timestamp or package data_limit in
Marzban must be replaced by PAYG's standard shape (expire=0, data_limit=300 GiB).
Without this, Marzban keeps expiring the account on its old prepay date even
though billing is already metered (live incident: group ghandehari, 2026-11-29).
"""

from __future__ import annotations

from app.marzban_client import marzban_client
from app.models import Account, utcnow
from app.services import GB, PAYG_DEFAULT_DATA_LIMIT_GB

PAYG_DEFAULT_DATA_LIMIT_BYTES = int(PAYG_DEFAULT_DATA_LIMIT_GB * GB)


class PaygShapeRejected(RuntimeError):
    """Raised when Marzban accepted the PUT but refused to clear expiry."""


def needs_payg_shape(account: Account) -> bool:
    """True when the account still exists in Marzban and either lacks the
    PAYG shape (expire=None/0, 300 GiB cap) or is stuck expired/limited."""
    if account.deleted_at is not None or account.status == "deleted_from_marzban":
        return False
    return not (
        account.expire in (None, 0)
        and account.data_limit == PAYG_DEFAULT_DATA_LIMIT_BYTES
        and account.status not in ("expired", "limited")
    )


async def apply_payg_shape_in_marzban(account: Account) -> bool:
    """Applies expire=0 and the 300 GiB soft cap in Marzban and mirrors the
    resulting fields onto `account` (without committing).

    Deliberately omits `status` from the PUT payload: Marzban's own update_user
    reactivates `expired` when expire=0 and `limited` when used_traffic < cap,
    while preserving `disabled` and `on_hold` — so an operator-disabled account
    never gets re-enabled behind their back.

    Returns True when Marzban was called and the account fields updated, or
    False when the account was already PAYG-shaped (or missing from Marzban).
    """
    if not needs_payg_shape(account):
        return False

    marzban_user = await marzban_client.modify_user(
        account.marzban_username,
        {"expire": 0, "data_limit": PAYG_DEFAULT_DATA_LIMIT_BYTES},
    )
    if marzban_user.get("expire") not in (0, None):
        raise PaygShapeRejected(
            f"Marzban did not accept the no-expiry shape (expire={marzban_user.get('expire')})"
        )
    account.expire = None
    account.data_limit = marzban_user.get("data_limit", PAYG_DEFAULT_DATA_LIMIT_BYTES)
    account.status = marzban_user.get("status", account.status)
    account.last_synced_at = utcnow()
    return True
