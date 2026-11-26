"""One-off (2026-11-26): restore the package debt that the prepay->payg flip erased.

Run INSIDE the backend container (same pattern as ledger_fixes_2026-10-27):
  ssh france-vpn 'docker exec -i -w /app marzban-admin-panel-backend-1 python -W ignore - [--apply] [--include 212]' < this_file.py

DEFAULT = DRY RUN (opens the DB read-only, prints the plan, writes nothing).
--apply   : sqlite .backup to /app/data/manual_backups/ first, then posts the charges
            through the SAME helpers the fixed endpoints use (bill_prepay_package_on_payg_entry).
--include : extra account ids that need an owner decision (see HOLD below).

Rule (same as a plan-end / manual settle): the package sold but never invoiced
(data_limit - billed_data_limit) is charged whole at the effective rate, then
billed_data_limit = data_limit.

AUTO set = accounts whose package is still readable from the live row AND was a real package:
  129 Zanjirchi (45 GiB, flipped 10-23), 176 Fateme_zn (25 GiB, flipped 11-03),
  group 5 ghandehari members 5/47/48/67/85 (flipped 11-26 10:52).
HOLD (owner decides, not applied unless --include):
  212 agha_reza_new : 300 GiB cap incl. +50/+200 GB added in Marzban by hand; package=1.5M vs metered~517k
  217 Mostafa_mother: 300 GiB cap was already the payg-shape cap before the flip (likely phantom)
  202 Sadr          : pre-flip package unknown (account newer than every backup)
NOT affected: 4 Matinipanah (billed==data_limit), 164 fayazi (unlimited), 3/19/98/64/46/89 (owner-run payg rebases).
"""
import shutil
import sqlite3
import sys
from datetime import datetime

APPLY = "--apply" in sys.argv
INCLUDE = {int(sys.argv[i + 1]) for i, a in enumerate(sys.argv) if a == "--include"}
AUTO = [129, 176, 5, 47, 48, 67, 85]
DB = "/app/data/vpn.db"
GB = 1024 ** 3
# Direct flips overwrote data_limit with the 300 GiB payg-shape cap, so the live row no
# longer shows the real package. Pre-flip values read from the nearest earlier backup
# (billed_data_limit was 0 in both): 129 in pre_deploy_backup_2026-10-23_payg-retail.db,
# 176 in pre-aentezari-20261030-195938.db.
PREFLIP_PACKAGE_GIB = {129: 45, 176: 25}

if APPLY:
    stamp = datetime.utcnow().strftime("%Y%m%d-%H%M%S")
    src = sqlite3.connect(DB)
    dst = sqlite3.connect(f"/app/data/manual_backups/pre-prepay-payg-restore-{stamp}.db")
    src.backup(dst)
    dst.close()
    src.close()
    print("backup written", stamp)
    from sqlmodel import Session, select  # noqa: E402
    from app.db import engine  # noqa: E402
    from app.models import Account, LedgerEntry  # noqa: E402
    from app.services import bill_prepay_package_on_payg_entry, snapshot_prepay_package_due  # noqa: E402

ro = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
ro.row_factory = sqlite3.Row
total = 0.0
plan = []
for aid in AUTO + sorted(INCLUDE):
    a = ro.execute("select id,marzban_username,customer_id,group_id,rate_per_gb,data_limit,billed_data_limit,deleted_at from account where id=?", (aid,)).fetchone()
    already = ro.execute("select count(*) from ledgerentry where account_id=? and voided_at is null and note like 'Package settlement at switch%'", (aid,)).fetchone()[0]
    g = ro.execute('select rate_per_gb from "group" where id=?', (a["group_id"],)).fetchone() if a["group_id"] else None
    rate = a["rate_per_gb"] if a["rate_per_gb"] is not None else (g["rate_per_gb"] if g and g["rate_per_gb"] is not None else ro.execute("select default_rate_per_gb from appsettings").fetchone()[0])
    due_gb = PREFLIP_PACKAGE_GIB.get(aid, max(0, (a["data_limit"] or 0) - (a["billed_data_limit"] or 0)) / GB)
    amt = round(due_gb * rate, 2)
    skip = "already restored" if already else ("deleted" if a["deleted_at"] else "")
    print(f"{aid:>4} {a['marzban_username']:<16} cust={a['customer_id']} package_unbilled={due_gb:g} GiB rate={rate:g} -> {amt:,.0f} {('SKIP: ' + skip) if skip else ''}")
    if not skip and amt > 0:
        total += amt
        plan.append(aid)
print(f"TOTAL to post: {total:,.0f}  ({len(plan)} accounts)  mode={'APPLY' if APPLY else 'DRY-RUN'}")

if APPLY:
    with Session(engine) as s:
        for aid in plan:
            acct = s.get(Account, aid)
            due = snapshot_prepay_package_due(s, acct)
            if aid in PREFLIP_PACKAGE_GIB and due:  # live data_limit is the 300 GiB cap, use the real package
                due["gb"] = float(PREFLIP_PACKAGE_GIB[aid])
                due["amount"] = round(due["gb"] * due["rate"], 2)
                due["consumed_gb"] = 0.0
                due["new_billed"] = acct.data_limit or 0  # payg ignores it; keeps a later payg->prepay flip free of phantom
            e = bill_prepay_package_on_payg_entry(
                s, acct, due, reason="restore: package erased by prepay->payg flip (fix 2026-11-26)", created_by="claude:restore-payg-package-2026-11-26")
            print("posted" if e else "nothing", aid, due and due["amount"])
        s.commit()
