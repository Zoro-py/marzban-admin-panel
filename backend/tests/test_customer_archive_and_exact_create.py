"""2026-11-30 owner asks:
  * «توی پنل اکانت نمیشه ساخت» -> POST /api/accounts/bulk with exact_name=True
    creates ONE account named exactly base_name (no numeric suffix), optionally
    born as payg (standard shape, no phantom package charge).
  * «اکانتش رو حذف کنم، customer‌اش رو نمیشه حذف کرد» -> DELETE /api/customers/{id}
    archives (soft delete), refuses with a reason while money / live accounts /
    group-rep / shop link remain, and POST .../restore brings it back.

Plain `python -m tests.test_customer_archive_and_exact_create` from backend/.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

_TMP_DB = Path(tempfile.mkdtemp(prefix="cust_archive_test_")) / "test.db"
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP_DB.as_posix()}"
os.environ.setdefault("MARZBAN_BASE_URL", "https://panel.test")
os.environ.setdefault("MARZBAN_USERNAME", "test")
os.environ.setdefault("MARZBAN_PASSWORD", "test")
os.environ["BOT_TOKEN"] = ""
os.environ["BOT_ADMIN_CHAT_ID"] = ""

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402
from sqlmodel import Session, select  # noqa: E402

from app import marzban_client as marzban_module  # noqa: E402
from app.auth import require_auth  # noqa: E402
from app.db import engine, init_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Account, AppSettings, BillingMode, Customer, Group, LedgerEntry  # noqa: E402
from app.services import GB  # noqa: E402

init_db()
failures: list[str] = []


def check(label: str, cond: bool, detail=None) -> None:
    print(f"[{'OK' if cond else 'FAIL'}] {label}" + (f" - {detail}" if detail is not None and not cond else ""))
    if not cond:
        failures.append(label)


existing_in_marzban: list[str] = ["taken_one"]
created_payloads: list[dict] = []


async def list_all_users(page_size: int = 200):
    return [{"username": u} for u in existing_in_marzban]


async def create_user(payload: dict) -> dict:
    created_payloads.append(payload)
    existing_in_marzban.append(payload["username"])
    return {"username": payload["username"], "used_traffic": 0, "lifetime_used_traffic": 0,
            "data_limit": payload.get("data_limit"), "expire": payload.get("expire"),
            "status": "active", "subscription_url": f"/sub/tok_{payload['username']}"}


marzban_module.marzban_client.list_all_users = list_all_users
marzban_module.marzban_client.create_user = create_user
app.dependency_overrides[require_auth] = lambda: "test-admin"
client = TestClient(app)

with Session(engine) as s:
    s.add(AppSettings(id=1, default_rate_per_gb=5000))
    s.commit()


def account(username: str) -> Account:
    with Session(engine) as s:
        return s.exec(select(Account).where(Account.marzban_username == username)).first()


# ── 1. exact-name single create ──────────────────────────────────────────
r = client.post("/api/accounts/bulk", json={"base_name": "niroo_shayan", "count": 1, "exact_name": True,
                                            "data_limit_gb": 50, "expire_days": 30})
check("1a. exact-name create accepted", r.status_code == 200, r.text[:200])
body = r.json()
check("1b. exactly the typed name, no numeric suffix", [i["marzban_username"] for i in body["items"]] == ["niroo_shayan"] and body["created"] == 1, body)
a = account("niroo_shayan")
check("1c. tracked, prepay, 50 GB package", a is not None and a.billing_mode == BillingMode.prepay and a.data_limit == 50 * GB)
with Session(engine) as s:
    cust = s.get(Customer, a.customer_id)
    check("1d. owned by an INDIVIDUAL customer of the same name (not a 'family')", cust.name == "niroo_shayan" and cust.kind == "individual")
    check("1e. no ledger row posted by creation", s.exec(select(LedgerEntry).where(LedgerEntry.account_id == a.id)).first() is None)

r = client.post("/api/accounts/bulk", json={"base_name": "taken_one", "count": 1, "exact_name": True})
check("1f. a TAKEN exact name is skipped, never renamed to taken_one1/2", r.status_code == 200 and r.json()["items"][0]["status"] == "skipped_exists" and r.json()["created"] == 0, r.text[:200])
r = client.post("/api/accounts/bulk", json={"base_name": "ab", "count": 1, "exact_name": True})
check("1g. under 3 characters is refused up front", r.status_code == 422)
r = client.post("/api/accounts/bulk", json={"base_name": "twice", "count": 2, "exact_name": True})
check("1h. exact_name with count 2 is refused", r.status_code == 422)
r = client.post("/api/accounts/bulk/preview", json={"base_name": "preview_me", "count": 1, "exact_name": True})
check("1i. preview shows the exact name", r.status_code == 200 and r.json()["names"][0]["marzban_username"] == "preview_me")

# ── 2. born as payg ──────────────────────────────────────────────────────
n = len(created_payloads)
r = client.post("/api/accounts/bulk", json={"base_name": "born_payg", "count": 1, "exact_name": True,
                                            "billing_mode": "payg", "data_limit_gb": 10, "expire_days": 5})
check("2a. payg create accepted", r.status_code == 200 and r.json()["created"] == 1, r.text[:200])
pl = created_payloads[n]
check("2b. sent to Marzban in payg's standard shape: 300 GiB, no expiry (inputs ignored)", pl["data_limit"] == 300 * GB and pl["expire"] is None, pl)
a = account("born_payg")
check("2c. stored as payg with the 300 GiB cap", a.billing_mode == BillingMode.payg and a.data_limit == 300 * GB and a.expire is None)
with Session(engine) as s:
    check("2d. zero ledger rows -> owes nothing (the niroo_shayan flow)", s.exec(select(LedgerEntry).where(LedgerEntry.account_id == a.id)).first() is None)

# batch mode is unchanged
r = client.post("/api/accounts/bulk", json={"base_name": "fam", "count": 2})
check("2e. classic batch still makes fam1, fam2", [i["marzban_username"] for i in r.json()["items"]] == ["fam1", "fam2"])
with Session(engine) as s:
    check("2f. batch customer is still a 'family'", s.get(Customer, account("fam1").customer_id).kind == "family")

# ── 3. customer archive ──────────────────────────────────────────────────
with Session(engine) as s:
    c_clean = Customer(name="clean")
    c_live = Customer(name="has-live")
    c_debt = Customer(name="owes")
    c_rep = Customer(name="rep")
    s.add_all([c_clean, c_live, c_debt, c_rep])
    s.commit()
    for c in (c_clean, c_live, c_debt, c_rep):
        s.refresh(c)
    s.add(Account(marzban_username="live_acc", customer_id=c_live.id, billing_mode=BillingMode.payg, data_limit=300 * GB))
    # a soft-deleted account and a settled history must NOT block the archive
    from app.models import utcnow  # noqa: E402
    s.add(Account(marzban_username="gone_acc", customer_id=c_clean.id, billing_mode=BillingMode.payg, deleted_at=utcnow()))
    s.add(LedgerEntry(type="charge", amount=100000, customer_id=c_clean.id, note="old"))
    s.add(LedgerEntry(type="credit", amount=100000, customer_id=c_clean.id, note="paid"))
    s.add(LedgerEntry(type="charge", amount=250000, customer_id=c_debt.id, note="unpaid"))
    s.add(Group(name="G", representative_customer_id=c_rep.id, billing_mode=BillingMode.payg))
    s.commit()
    ids = dict(clean=c_clean.id, live=c_live.id, debt=c_debt.id, rep=c_rep.id)

r = client.delete(f"/api/customers/{ids['live']}")
check("3a. live account blocks the delete, with the account named", r.status_code == 409 and "live_acc" in r.json()["detail"], r.text[:200])
r = client.delete(f"/api/customers/{ids['debt']}")
check("3b. an unpaid balance blocks the delete and says how much", r.status_code == 409 and "250,000" in r.json()["detail"], r.text[:200])
r = client.delete(f"/api/customers/{ids['rep']}")
check("3c. a group representative cannot be removed", r.status_code == 409 and "گروه" in r.json()["detail"], r.text[:200])

r = client.delete(f"/api/customers/{ids['clean']}")
check("3d. settled customer whose account was deleted CAN be removed (owner's case)", r.status_code == 200 and r.json()["archived_at"] is not None, r.text[:200])
listed = [c["id"] for c in client.get("/api/customers").json()]
check("3e. archived customer disappears from the list", ids["clean"] not in listed and ids["live"] in listed)
check("3f. ...but is there with include_archived", ids["clean"] in [c["id"] for c in client.get("/api/customers?include_archived=true").json()])
with Session(engine) as s:
    check("3g. history untouched: ledger rows and the deleted account still reference it",
          len(s.exec(select(LedgerEntry).where(LedgerEntry.customer_id == ids["clean"])).all()) == 2
          and s.exec(select(Account).where(Account.customer_id == ids["clean"])).first() is not None)
check("3h. deleting twice is harmless", client.delete(f"/api/customers/{ids['clean']}").status_code == 200)
check("3i. unknown customer -> 404", client.delete("/api/customers/99999").status_code == 404)

r = client.post(f"/api/customers/{ids['clean']}/restore")
check("3j. restore brings them back", r.status_code == 200 and r.json()["archived_at"] is None
      and ids["clean"] in [c["id"] for c in client.get("/api/customers").json()])

# a new family batch under an archived same-named customer revives it
client.delete(f"/api/customers/{ids['clean']}")
r = client.post("/api/accounts/bulk", json={"base_name": "clean", "count": 1, "exact_name": True})
check("3k. creating an account for an archived customer's name revives them (no hidden owner)",
      r.status_code == 200 and ids["clean"] in [c["id"] for c in client.get("/api/customers").json()], r.text[:200])

print()
if failures:
    print(f"{len(failures)} FAILURES: {failures}")
    sys.exit(1)
print("All customer-archive and exact-create cases passed.")
