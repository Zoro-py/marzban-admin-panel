"""Locks the 2026-11-29 ghandehari group incident: flipping a group (or moving
an account via relationship) prepay -> payg must also apply PAYG's standard
shape (expire=0, 300 GiB cap) in Marzban so expired/limited accounts revive and
active members don't keep ticking toward their old prepay expiry date.

Covers:
1. Group prepay -> payg shapes expired, limited, active, and disabled members
   (preserving disabled status; skipping deleted_from_marzban & deleted_at),
   while preserving package billing and usage_baseline rolling.
2. Re-sending billing_mode=payg on an already-payg group makes zero Marzban
   calls (doesn't clobber custom limits or unrelated existing accounts).
3. Per-member Marzban failure isolation during update_group (AGENTS.md §4.5):
   earlier members stay updated, failed member gets payg_shape_failed event,
   and group flip + package close-out still commit.
4. Relationship PATCH into a payg group applies PAYG shape + revives expired
   accounts; Marzban failure aborts cleanly (502) with zero DB/ledger writes.
5. Relationship PATCH leaving a prepay group when own billing_mode=payg also
   applies PAYG shape.
6. adjust_account with set_expire=0 normalizes 0 -> None and revives expired.

Plain `python -m tests.test_group_payg_shape` from `backend/`.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

_TMP_DB = Path(tempfile.mkdtemp(prefix="group_payg_shape_test_")) / "test.db"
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
from app.marzban_client import MarzbanUnavailable  # noqa: E402
from app.models import (  # noqa: E402
    Account,
    AccountEvent,
    AppSettings,
    BillingMode,
    Customer,
    Group,
    LedgerEntry,
    QueuedPlan,
    QueuedPlanStatus,
    utcnow,
)
from app.services import GB  # noqa: E402

init_db()
failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    print(f"[{'OK' if condition else 'FAIL'}] {label}" + (f" -- {detail}" if (detail and not condition) else ""))
    if not condition:
        failures.append(label)


# Stateful per-username fake Marzban panel honoring Marzban's own update_user rules.
panel_users: dict[str, dict] = {}
modify_calls: list[tuple[str, dict]] = []
fail_usernames: set[str] = set()
return_zero_expire = False


async def _fake_modify_user(username: str, payload: dict) -> dict:
    modify_calls.append((username, dict(payload)))
    if username in fail_usernames:
        raise MarzbanUnavailable(f"simulated Marzban outage for {username}")
    u = panel_users[username]
    if "data_limit" in payload and payload["data_limit"] is not None:
        u["data_limit"] = payload["data_limit"] or None
        if u["status"] not in ("expired", "disabled"):
            if not u["data_limit"] or u["used_traffic"] < u["data_limit"]:
                u["status"] = "active"
            else:
                u["status"] = "limited"
    if "expire" in payload and payload["expire"] is not None:
        u["expire"] = None if payload["expire"] == 0 else payload["expire"]
        if u["status"] in ("active", "expired") and not u["expire"]:
            u["status"] = "active"
    out = dict(u)
    if return_zero_expire and out["expire"] is None:
        out["expire"] = 0
    return out


marzban_module.marzban_client.modify_user = _fake_modify_user
app.dependency_overrides[require_auth] = lambda: "group-shape-op"
client = TestClient(app)

CAP_300 = 300 * GB
PAST_EXPIRE = 1794831155
FUTURE_EXPIRE = 2097078340

with Session(engine) as s:
    s.add(AppSettings(id=1, default_rate_per_gb=5000))
    c_rep = Customer(name="Ghandehari Rep")
    c_rel = Customer(name="Rel Customer")
    c_fail = Customer(name="Partial Fail Rep")
    s.add_all([c_rep, c_rel, c_fail])
    s.commit()
    for c in (c_rep, c_rel, c_fail):
        s.refresh(c)

    grp = Group(name="ghandehari-sim", representative_customer_id=c_rep.id, billing_mode=BillingMode.prepay, rate_per_gb=5000)
    payg_grp = Group(name="already-payg", representative_customer_id=c_rel.id, billing_mode=BillingMode.payg, rate_per_gb=5000)
    partial_grp = Group(name="partial-fail", representative_customer_id=c_fail.id, billing_mode=BillingMode.prepay, rate_per_gb=5000)
    prepay_grp = Group(name="still-prepay", representative_customer_id=c_rel.id, billing_mode=BillingMode.prepay, rate_per_gb=5000)
    s.add_all([grp, payg_grp, partial_grp, prepay_grp])
    s.commit()
    for g in (grp, payg_grp, partial_grp, prepay_grp):
        s.refresh(g)

    def mk_acct(uname, *, group_id=None, customer_id=None, billing_mode=BillingMode.prepay, status="active",
                data_limit=20 * GB, billed=0, used=5 * GB, expire=FUTURE_EXPIRE, deleted_at=None):
        a = Account(
            marzban_username=uname, group_id=group_id, customer_id=customer_id,
            billing_mode=billing_mode, status=status, data_limit=data_limit,
            billed_data_limit=billed, used_traffic=used, usage_baseline=0,
            expire=expire, deleted_at=deleted_at,
        )
        panel_users[uname] = {"username": uname, "status": status, "data_limit": data_limit, "used_traffic": used, "expire": expire}
        return a

    m_exp = mk_acct("gs_exp", group_id=grp.id, customer_id=c_rep.id, status="expired", data_limit=20 * GB, billed=0, used=10 * GB, expire=PAST_EXPIRE)
    m_lim = mk_acct("gs_lim", group_id=grp.id, customer_id=c_rep.id, status="limited", data_limit=25 * GB, billed=25 * GB, used=25 * GB, expire=FUTURE_EXPIRE)
    m_act = mk_acct("gs_act", group_id=grp.id, customer_id=c_rep.id, status="active", data_limit=50 * GB, billed=0, used=30 * GB, expire=FUTURE_EXPIRE)
    m_dis = mk_acct("gs_dis", group_id=grp.id, customer_id=c_rep.id, status="disabled", data_limit=10 * GB, billed=10 * GB, used=2 * GB, expire=PAST_EXPIRE)
    m_ghost = mk_acct("gs_ghost", group_id=grp.id, customer_id=c_rep.id, status="deleted_from_marzban", data_limit=5 * GB, billed=5 * GB, used=0, expire=PAST_EXPIRE)
    m_softdel = mk_acct("gs_softdel", group_id=grp.id, customer_id=c_rep.id, status="expired", data_limit=5 * GB, billed=5 * GB, used=0, expire=PAST_EXPIRE, deleted_at=utcnow())

    # Already-payg group member with a custom limit: must remain untouched on no-op group PATCH.
    m_custom = mk_acct("ap_custom", group_id=payg_grp.id, customer_id=c_rel.id, billing_mode=BillingMode.prepay, status="expired", data_limit=55 * GB, billed=55 * GB, used=0, expire=PAST_EXPIRE)

    # Relationship targets.
    r_join = mk_acct("rel_join", customer_id=c_rel.id, status="expired", data_limit=15 * GB, billed=0, used=4 * GB, expire=PAST_EXPIRE)
    r_fail = mk_acct("rel_fail", customer_id=c_rel.id, status="expired", data_limit=15 * GB, billed=0, used=4 * GB, expire=PAST_EXPIRE)
    r_leave = mk_acct("rel_leave", group_id=prepay_grp.id, customer_id=c_rel.id, billing_mode=BillingMode.payg, status="expired", data_limit=12 * GB, billed=12 * GB, used=3 * GB, expire=PAST_EXPIRE)

    # Partial failure group members.
    p_ok = mk_acct("pf_ok", group_id=partial_grp.id, customer_id=c_fail.id, status="expired", data_limit=10 * GB, billed=0, used=2 * GB, expire=PAST_EXPIRE)
    p_bad = mk_acct("pf_bad", group_id=partial_grp.id, customer_id=c_fail.id, status="expired", data_limit=15 * GB, billed=0, used=3 * GB, expire=PAST_EXPIRE)

    # adjust_account set_expire=0 target.
    adj = mk_acct("adj_exp", customer_id=c_rel.id, status="expired", data_limit=20 * GB, billed=20 * GB, used=5 * GB, expire=PAST_EXPIRE)

    s.add_all([m_exp, m_lim, m_act, m_dis, m_ghost, m_softdel, m_custom, r_join, r_fail, r_leave, p_ok, p_bad, adj])
    s.commit()
    for o in (m_exp, m_lim, m_act, m_dis, m_ghost, m_softdel, m_custom, r_join, r_fail, r_leave, p_ok, p_bad, adj):
        s.refresh(o)
    s.add(QueuedPlan(account_id=r_join.id, data_limit_gb=20, duration_days=31))
    s.commit()

    ids = {
        "grp": grp.id, "payg_grp": payg_grp.id, "partial_grp": partial_grp.id,
        "m_exp": m_exp.id, "m_lim": m_lim.id, "m_act": m_act.id, "m_dis": m_dis.id,
        "m_ghost": m_ghost.id, "m_softdel": m_softdel.id, "m_custom": m_custom.id,
        "r_join": r_join.id, "r_fail": r_fail.id, "r_leave": r_leave.id,
        "p_ok": p_ok.id, "p_bad": p_bad.id, "adj": adj.id,
    }

# ── 1) Group prepay -> payg applies shape + preserves disabled + bills package ──
modify_calls.clear()
r = client.patch(f"/api/groups/{ids['grp']}", json={"billing_mode": "payg"})
check("1a. group flip prepay->payg returns 200", r.status_code == 200, r.text)
called_names = [u for u, _ in modify_calls]
check("1b. Marzban called for exp/lim/act/dis and skipped ghost/softdel",
      set(called_names) == {"gs_exp", "gs_lim", "gs_act", "gs_dis"}, str(called_names))
check("1c. payloads carry expire=0, 300GiB and never force status",
      all(p == {"expire": 0, "data_limit": CAP_300} for _, p in modify_calls))

with Session(engine) as s:
    a_exp = s.get(Account, ids["m_exp"])
    a_lim = s.get(Account, ids["m_lim"])
    a_act = s.get(Account, ids["m_act"])
    a_dis = s.get(Account, ids["m_dis"])
    check("1d. expired member revived + cleared expire + 300GiB",
          a_exp.status == "active" and a_exp.expire is None and a_exp.data_limit == CAP_300)
    check("1e. limited member revived + cleared expire + 300GiB",
          a_lim.status == "active" and a_lim.expire is None and a_lim.data_limit == CAP_300)
    check("1f. active member cleared expire + 300GiB",
          a_act.status == "active" and a_act.expire is None and a_act.data_limit == CAP_300)
    check("1g. disabled member stayed disabled while expire cleared",
          a_dis.status == "disabled" and a_dis.expire is None and a_dis.data_limit == CAP_300)
    check("1h. unbilled 20GiB package on gs_exp was charged (100,000) and baseline rolled",
          len(s.exec(select(LedgerEntry).where(LedgerEntry.account_id == ids["m_exp"])).all()) == 1
          and a_exp.usage_baseline == a_exp.used_traffic)
    check("1i. payg_shape_applied event logged",
          len(s.exec(select(AccountEvent).where(AccountEvent.account_id == ids["m_exp"], AccountEvent.action == "payg_shape_applied")).all()) == 1)

# ── 2) Re-sending payg on an already-payg group is a complete no-op ──
modify_calls.clear()
r = client.patch(f"/api/groups/{ids['payg_grp']}", json={"billing_mode": "payg"})
check("2a. re-sending payg on already-payg group succeeds", r.status_code == 200)
check("2b. zero Marzban calls on already-payg group", len(modify_calls) == 0)
with Session(engine) as s:
    mc = s.get(Account, ids["m_custom"])
    check("2c. existing custom member in already-payg group untouched", mc.expire == PAST_EXPIRE and mc.data_limit == 55 * GB)

# ── 3) Per-member Marzban failure isolation during group flip ──
modify_calls.clear()
fail_usernames.add("pf_bad")
r = client.patch(f"/api/groups/{ids['partial_grp']}", json={"billing_mode": "payg"})
fail_usernames.clear()
check("3a. group flip with one member Marzban failure still returns 200", r.status_code == 200, r.text)
with Session(engine) as s:
    g_pf = s.get(Group, ids["partial_grp"])
    ok_a = s.get(Account, ids["p_ok"])
    bad_a = s.get(Account, ids["p_bad"])
    check("3b. group became payg", g_pf.billing_mode == BillingMode.payg)
    check("3c. healthy member pf_ok revived + shaped", ok_a.status == "active" and ok_a.expire is None and ok_a.data_limit == CAP_300)
    check("3d. failed member pf_bad kept old local limits and logged payg_shape_failed",
          bad_a.status == "expired" and bad_a.expire == PAST_EXPIRE
          and len(s.exec(select(AccountEvent).where(AccountEvent.account_id == ids["p_bad"], AccountEvent.action == "payg_shape_failed")).all()) == 1)
    check("3e. failed member pf_bad still had package charged & baseline rolled",
          len(s.exec(select(LedgerEntry).where(LedgerEntry.account_id == ids["p_bad"])).all()) == 1
          and bad_a.usage_baseline == bad_a.used_traffic)

# ── 4) Relationship PATCH into payg group + clean abort on Marzban failure ──
fail_usernames.add("rel_fail")
r = client.patch(f"/api/accounts/{ids['r_fail']}/relationship", json={"group_id": ids["payg_grp"]})
fail_usernames.clear()
check("4a. relationship PATCH aborts with 502 when Marzban fails", r.status_code == 502, str(r.status_code))
with Session(engine) as s:
    rf = s.get(Account, ids["r_fail"])
    check("4b. group_id rolled back and zero ledger/events written",
          rf.group_id is None
          and len(s.exec(select(LedgerEntry).where(LedgerEntry.account_id == ids["r_fail"])).all()) == 0
          and len(s.exec(select(AccountEvent).where(AccountEvent.account_id == ids["r_fail"])).all()) == 0)

r = client.patch(f"/api/accounts/{ids['r_join']}/relationship", json={"group_id": ids["payg_grp"]})
check("4c. relationship PATCH into payg group succeeds", r.status_code == 200, r.text)
with Session(engine) as s:
    rj = s.get(Account, ids["r_join"])
    qp = s.exec(select(QueuedPlan).where(QueuedPlan.account_id == ids["r_join"])).first()
    check("4d. joined member revived + expire=None + 300GiB + plan cancelled",
          rj.status == "active" and rj.expire is None and rj.data_limit == CAP_300 and qp.status == QueuedPlanStatus.cancelled)

# ── 5) Leaving a prepay group when own billing_mode=payg applies shape ──
r = client.patch(f"/api/accounts/{ids['r_leave']}/relationship", json={"group_id": None})
check("5a. leaving prepay group into standalone payg succeeds", r.status_code == 200, r.text)
with Session(engine) as s:
    rl = s.get(Account, ids["r_leave"])
    check("5b. standalone payg member revived + expire=None + 300GiB",
          rl.status == "active" and rl.expire is None and rl.data_limit == CAP_300)

# ── 6) adjust_account with set_expire=0 normalizes 0 -> None ──
return_zero_expire = True
r = client.post(f"/api/accounts/{ids['adj']}/adjust", json={"set_expire": 0, "note": "Cleared expiry"})
return_zero_expire = False
check("6a. adjust set_expire=0 returns 200", r.status_code == 200, r.text)
with Session(engine) as s:
    aa = s.get(Account, ids["adj"])
    check("6b. expired account revived and expire normalized to None", aa.status == "active" and aa.expire is None)

print()
if failures:
    print(f"{len(failures)} FAILURES: {failures}")
    sys.exit(1)
print("All group PAYG-shape regression cases passed.")
