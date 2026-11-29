"""One-off (2026-11-29): apply PAYG standard shape (expire=0, data_limit=300 GiB)
to group 5 (ghandehari) members on france-vpn so the 4 expired accounts reactivate
and the 5th (Ghandehari, expiring 2026-12-12) does not suffer the same expiry.

Leaves saeed_keivanfar (group 3) and every other account untouched, and writes
zero LedgerEntry rows / leaves usage_baseline and used_traffic intact.

Run INSIDE the backend container:
  ssh france-vpn 'docker exec -i -w /app marzban-admin-panel-backend-1 python -W ignore - [--apply]' < this_file.py
"""
import asyncio
import os
import sqlite3
import sys
from datetime import datetime, timezone

APPLY = "--apply" in sys.argv
GROUP_ID = 5
DB = "/app/data/vpn.db"
GB = 1024 ** 3
TARGET_DATA_LIMIT = int(300 * GB)


def print_plan(ro: sqlite3.Connection) -> list[int]:
    grp = ro.execute('SELECT id, name, billing_mode FROM "group" WHERE id=?', (GROUP_ID,)).fetchone()
    if not grp:
        raise RuntimeError(f"Group {GROUP_ID} not found")
    print(f"Target group: id={grp['id']} name={grp['name']} billing_mode={grp['billing_mode']}")
    rows = ro.execute(
        "SELECT id, marzban_username, status, data_limit, expire, used_traffic, usage_baseline, deleted_at "
        "FROM account WHERE group_id=? ORDER BY id",
        (GROUP_ID,),
    ).fetchall()
    target_ids: list[int] = []
    for r in rows:
        dl_gb = (r["data_limit"] or 0) / GB if r["data_limit"] is not None else None
        skip = ""
        if r["deleted_at"] is not None:
            skip = "SKIP: deleted_at set"
        elif r["status"] in ("disabled", "deleted_from_marzban"):
            skip = f"SKIP: status={r['status']}"
        elif r["expire"] in (None, 0) and r["data_limit"] == TARGET_DATA_LIMIT and r["status"] == "active":
            skip = "SKIP: already PAYG-shaped & active"
        print(
            f"  id={r['id']:>3} user={r['marzban_username']:<14} status={r['status']:<8} "
            f"dl={dl_gb} GiB expire={r['expire']} -> expire=0 dl=300 GiB {skip}"
        )
        if not skip:
            target_ids.append(r["id"])
    print(f"Planned updates: {len(target_ids)} account(s) | mode={'APPLY' if APPLY else 'DRY-RUN'}")
    return target_ids


async def apply_changes(target_ids: list[int]) -> None:
    os.makedirs("/app/data/manual_backups", exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    backup_path = f"/app/data/manual_backups/pre-ghandehari-payg-shape-{stamp}.db"
    src = sqlite3.connect(DB)
    dst = sqlite3.connect(backup_path)
    src.backup(dst)
    dst.close()
    src.close()
    print(f"Backup written: {backup_path}")

    from sqlmodel import Session
    from app.db import engine
    from app.marzban_client import marzban_client
    from app.models import Account, AccountEvent, LedgerSource, utcnow

    for aid in target_ids:
        with Session(engine) as session:
            acct = session.get(Account, aid)
            if not acct or acct.group_id != GROUP_ID or acct.deleted_at is not None:
                print(f"  SKIP id={aid}: missing or outside group {GROUP_ID}")
                continue
            if acct.status in ("disabled", "deleted_from_marzban"):
                print(f"  SKIP id={aid} ({acct.marzban_username}): status={acct.status}")
                continue
            try:
                mu = await marzban_client.modify_user(
                    acct.marzban_username,
                    {"expire": 0, "data_limit": TARGET_DATA_LIMIT},
                )
                if mu.get("expire") not in (0, None):
                    raise RuntimeError(f"Marzban kept expire={mu.get('expire')}")
                if mu.get("status") != "active":
                    # Explicit fallback in case panel kept an expired status after expire=0
                    mu = await marzban_client.modify_user(
                        acct.marzban_username,
                        {"status": "active"},
                    )
            except Exception as exc:
                print(f"  FAIL id={aid} ({acct.marzban_username}): {exc}")
                continue

            now = utcnow()
            old_dl_gb = (acct.data_limit or 0) / GB if acct.data_limit is not None else None
            old_exp = acct.expire
            acct.expire = None
            acct.data_limit = mu.get("data_limit", TARGET_DATA_LIMIT)
            acct.status = mu.get("status", acct.status)
            acct.last_synced_at = now
            session.add(acct)
            session.add(
                AccountEvent(
                    account_id=acct.id,
                    action="payg_shape_applied",
                    detail=(
                        f"payg shape applied for group {GROUP_ID} (ghandehari): "
                        f"expire {old_exp} -> None, data_limit {old_dl_gb} -> 300 GB, status={acct.status}"
                    ),
                    source=LedgerSource.web,
                    created_by="ops:ghandehari-payg-shape-2026-11-29",
                )
            )
            session.commit()
            print(
                f"  OK id={aid} ({acct.marzban_username}): status={acct.status} "
                f"expire={acct.expire} data_limit={acct.data_limit / GB:g} GiB"
            )


def main() -> None:
    ro = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    ro.row_factory = sqlite3.Row
    target_ids = print_plan(ro)
    ro.close()
    if APPLY and target_ids:
        asyncio.run(apply_changes(target_ids))


if __name__ == "__main__":
    main()
