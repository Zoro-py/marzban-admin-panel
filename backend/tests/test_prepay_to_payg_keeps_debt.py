"""Locks the 2026-11-26 owner report: «هر اکانتی رو از prepay میکنم payg یهو
بدهیش صفر میشه» (live: group ghandehari, agha_reza_new).

Mechanism: prepay's pending is the un-invoiced PACKAGE (data_limit -
billed_data_limit); payg's pending is used_traffic - usage_baseline. The
prepay->payg flip rolled usage_baseline to used_traffic and left the package
un-invoiced, so pending collapsed from "the package" to 0 with no ledger row.
Fix: the flip closes the package out exactly like a plan-end settle does
(charge the whole package at the OLD rate, billed_data_limit = data_limit).

Covers all three flip paths (direct billing PATCH, relationship PATCH into a
payg group, group billing_mode PATCH), the nothing-owed cases (already billed,
unlimited, no customer), and that the customer's net (posted + pending) is
the SAME before and after the flip.

Plain `python -m tests.test_prepay_to_payg_keeps_debt` from `backend/`.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

_TMP_DB = Path(tempfile.mkdtemp(prefix="prepay_payg_debt_test_")) / "test.db"
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP_DB.as_posix()}"
os.environ.setdefault("MARZBAN_BASE_URL", "https://panel.test")
os.environ.setdefault("MARZBAN_USERNAME", "test")
os.environ.setdefault("MARZBAN_PASSWORD", "test")
for _k in ("BOT_TOKEN", "BOT_ADMIN_CHAT_ID", "SHOP_BOT_TOKEN", "SHOP_BOT_API_KEY", "DELEGATE_BOT_API_KEY"):
    os.environ[_k] = ""

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402
from sqlmodel import Session, select  # noqa: E402

from app import marzban_client as marzban_module  # noqa: E402
from app.auth import require_auth  # noqa: E402
from app.db import engine, init_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Account, AccountEvent, AppSettings, BillingMode, Customer, Group, LedgerEntry  # noqa: E402
from app.services import GB, MoneyBook  # noqa: E402

init_db()
failures: list[str] = []


def check(label: str, condition: bool) -> None:
    print(f"[{'OK' if condition else 'FAIL'}] {label}")
    if not condition:
        failures.append(label)


async def _fake_modify_user(username: str, payload: dict) -> dict:
    return {"username": username, "expire": payload.get("expire"), "data_limit": payload.get("data_limit"), "status": "active"}


marzban_module.marzban_client.modify_user = _fake_modify_user
app.dependency_overrides[require_auth] = lambda: "debt-operator"
client = TestClient(app)


def net(customer_id: int) -> float:
    with Session(engine) as s:
        return MoneyBook(s).customer_net(s.get(Customer, customer_id))


def charges(account_id: int) -> list[LedgerEntry]:
    with Session(engine) as s:
        return list(s.exec(select(LedgerEntry).where(LedgerEntry.account_id == account_id, LedgerEntry.type == "charge")).all())


def events(account_id: int, action: str) -> list[AccountEvent]:
    with Session(engine) as s:
        return list(s.exec(select(AccountEvent).where(AccountEvent.account_id == account_id, AccountEvent.action == action)).all())


with Session(engine) as s:
    s.add(AppSettings(id=1, default_rate_per_gb=5000))
    c_direct, c_rel, c_grp, c_billed, c_unl = (Customer(name=n) for n in ("direct", "rel", "grp", "billed", "unlimited"))
    s.add_all([c_direct, c_rel, c_grp, c_billed, c_unl])
    s.commit()
    for c in (c_direct, c_rel, c_grp, c_billed, c_unl):
        s.refresh(c)
    # 100 GB package never invoiced, 60 GB used (the agha_reza_new shape).
    direct = Account(marzban_username="d-direct", customer_id=c_direct.id, billing_mode=BillingMode.prepay,
                     data_limit=100 * GB, billed_data_limit=0, used_traffic=60 * GB, usage_baseline=0)
    rel = Account(marzban_username="d-rel", customer_id=c_rel.id, billing_mode=BillingMode.prepay,
                  data_limit=20 * GB, billed_data_limit=5 * GB, used_traffic=8 * GB, usage_baseline=0)
    billed = Account(marzban_username="d-billed", customer_id=c_billed.id, billing_mode=BillingMode.prepay,
                     data_limit=40 * GB, billed_data_limit=40 * GB, used_traffic=30 * GB, usage_baseline=0)
    unl = Account(marzban_username="d-unl", customer_id=c_unl.id, billing_mode=BillingMode.prepay,
                  data_limit=None, billed_data_limit=0, used_traffic=3 * GB, usage_baseline=0)
    payg_grp = Group(name="payg target", representative_customer_id=c_rel.id, billing_mode=BillingMode.payg, rate_per_gb=4000)
    grp = Group(name="ghandehari-like", representative_customer_id=c_grp.id, billing_mode=BillingMode.prepay, rate_per_gb=5000)
    s.add_all([direct, rel, billed, unl, payg_grp, grp])
    s.commit()
    for o in (direct, rel, billed, unl, payg_grp, grp):
        s.refresh(o)
    g1 = Account(marzban_username="d-g1", group_id=grp.id, customer_id=c_grp.id, billing_mode=BillingMode.prepay,
                 data_limit=50 * GB, billed_data_limit=0, used_traffic=30 * GB, usage_baseline=0)
    g2 = Account(marzban_username="d-g2", group_id=grp.id, customer_id=c_grp.id, billing_mode=BillingMode.prepay,
                 data_limit=20 * GB, billed_data_limit=20 * GB, used_traffic=16 * GB, usage_baseline=0)
    s.add_all([g1, g2])
    s.commit()
    for o in (g1, g2):
        s.refresh(o)
    ids = dict(direct=direct.id, rel=rel.id, billed=billed.id, unl=unl.id, payg_grp=payg_grp.id, grp=grp.id, g1=g1.id, g2=g2.id,
               c_direct=c_direct.id, c_rel=c_rel.id, c_grp=c_grp.id, c_billed=c_billed.id, c_unl=c_unl.id)

# 1) direct billing PATCH on a standalone prepay account (agha_reza_new)
before = net(ids["c_direct"])
check("1a. before the flip the customer owes the whole package (100 GB x 5000)", abs(before - 500000) < 0.01)
r = client.patch(f"/api/accounts/{ids['direct']}/billing", json={"billing_mode": "payg"})
check("1b. flip accepted", r.status_code == 200)
ch = charges(ids["direct"])
check("1c. one package charge of 500000 for 100 GB", len(ch) == 1 and abs(ch[0].amount - 500000) < 0.01 and abs(ch[0].gb_amount - 100) < 0.001)
check("1d. net debt is UNCHANGED by the flip (was the bug: dropped to 0)", abs(net(ids["c_direct"]) - before) < 0.01)
with Session(engine) as s:
    a = s.get(Account, ids["direct"])
    check("1e. package marked billed and payg usage baseline rolled", a.billed_data_limit == 100 * GB and a.usage_baseline == a.used_traffic)
check("1f. audit event written", len(events(ids["direct"], "prepay_package_billed_on_payg_entry")) == 1)

# 2) relationship PATCH into a payg group (rate must be the OLD one: default 5000)
before = net(ids["c_rel"])
check("2a. before: 15 GB un-invoiced x 5000 = 75000", abs(before - 75000) < 0.01)
r = client.patch(f"/api/accounts/{ids['rel']}/relationship", json={"group_id": ids["payg_grp"]})
check("2b. move accepted", r.status_code == 200)
ch = charges(ids["rel"])
check("2c. charged at the OLD (pre-move) rate: 15 GB x 5000", len(ch) == 1 and abs(ch[0].amount - 75000) < 0.01)
check("2d. net debt unchanged by the move", abs(net(ids["c_rel"]) - before) < 0.01)

# 3) group billing_mode PATCH prepay->payg (group ghandehari): only members with an un-invoiced package are charged
before = net(ids["c_grp"])
check("3a. before: g1 50 GB x 5000 = 250000, g2 fully billed", abs(before - 250000) < 0.01)
r = client.patch(f"/api/groups/{ids['grp']}", json={"billing_mode": "payg"})
check("3b. group flip accepted", r.status_code == 200)
check("3c. g1 charged 250000, g2 nothing", len(charges(ids["g1"])) == 1 and abs(charges(ids["g1"])[0].amount - 250000) < 0.01 and len(charges(ids["g2"])) == 0)
check("3d. group net debt unchanged by the flip", abs(net(ids["c_grp"]) - before) < 0.01)
with Session(engine) as s:
    check("3e. charge carries the group id", s.exec(select(LedgerEntry).where(LedgerEntry.account_id == ids["g1"])).first().group_id == ids["grp"])
r = client.patch(f"/api/groups/{ids['grp']}", json={"billing_mode": "payg"})
check("3f. re-sending payg is a no-op: no second charge", len(charges(ids["g1"])) == 1)

# 4) nothing owed -> nothing posted
client.patch(f"/api/accounts/{ids['billed']}/billing", json={"billing_mode": "payg"})
check("4a. fully billed package: no charge", len(charges(ids["billed"])) == 0 and not events(ids["billed"], "prepay_package_billed_on_payg_entry"))
client.patch(f"/api/accounts/{ids['unl']}/billing", json={"billing_mode": "payg"})
check("4b. unlimited prepay (no package): no charge", len(charges(ids["unl"])) == 0)

# 5) the same flip twice never double-charges
client.patch(f"/api/accounts/{ids['direct']}/billing", json={"billing_mode": "prepay"})
client.patch(f"/api/accounts/{ids['direct']}/billing", json={"billing_mode": "payg"})
check("5a. payg->prepay->payg right away posts no second package charge", len(charges(ids["direct"])) == 1)

# 6) 2026-11-30 niroo_shayan: a freshly created, never-used, never-invoiced
#    account flipped to payg must NOT be charged the default package.
with Session(engine) as s:
    c_new, c_new_led, c_new_used = (Customer(name=n) for n in ("fresh", "fresh-with-ledger", "fresh-used"))
    s.add_all([c_new, c_new_led, c_new_used])
    s.commit()
    for c in (c_new, c_new_led, c_new_used):
        s.refresh(c)
    fresh = Account(marzban_username="d-fresh", customer_id=c_new.id, billing_mode=BillingMode.prepay,
                    data_limit=300 * GB, billed_data_limit=0, used_traffic=0, usage_baseline=0)
    fresh_led = Account(marzban_username="d-fresh-led", customer_id=c_new_led.id, billing_mode=BillingMode.prepay,
                        data_limit=100 * GB, billed_data_limit=0, used_traffic=0, usage_baseline=0)
    fresh_used = Account(marzban_username="d-fresh-used", customer_id=c_new_used.id, billing_mode=BillingMode.prepay,
                         data_limit=100 * GB, billed_data_limit=0, used_traffic=1 * GB, usage_baseline=0)
    s.add_all([fresh, fresh_led, fresh_used])
    s.commit()
    for a in (fresh, fresh_led, fresh_used):
        s.refresh(a)
    s.add(LedgerEntry(type="charge", amount=1000, customer_id=c_new_led.id, account_id=fresh_led.id, note="earlier sale"))
    s.commit()
    fids = dict(fresh=fresh.id, led=fresh_led.id, used=fresh_used.id, c_new=c_new.id)
r = client.patch(f"/api/accounts/{fids['fresh']}/billing", json={"billing_mode": "payg"})
check("6a. flip of a pristine account accepted", r.status_code == 200)
check("6b. pristine account is NOT charged the default 300 GB package", len(charges(fids["fresh"])) == 0 and net(fids["c_new"]) == 0)
check("6c. skipped silently without a billed event", not events(fids["fresh"], "prepay_package_billed_on_payg_entry"))
client.patch(f"/api/accounts/{fids['led']}/billing", json={"billing_mode": "payg"})
check("6d. an account that already has a ledger row keeps the close-out charge", len(charges(fids["led"])) == 2)
client.patch(f"/api/accounts/{fids['used']}/billing", json={"billing_mode": "payg"})
check("6e. an account with real usage keeps the close-out charge", len(charges(fids["used"])) == 1)

print()
if failures:
    print(f"{len(failures)} FAILURES: {failures}")
    sys.exit(1)
print("All prepay->payg debt-preservation cases passed.")
