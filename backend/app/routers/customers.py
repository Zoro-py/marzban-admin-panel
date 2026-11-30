from collections import defaultdict
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlmodel import Session, select

from app.auth import require_auth
from app.db import get_session
from app.models import Account, Customer, Group
from app.schemas import AccountRow, CustomerCreate, CustomerRead, CustomerUpdate, CustomerWithBalance
from app.services import MoneyBook, enrich_accounts

router = APIRouter(prefix="/api/customers", tags=["customers"], dependencies=[Depends(require_auth)])


def _represented_groups(session: Session) -> dict[int, list[Group]]:
    by_rep: dict[int, list[Group]] = defaultdict(list)
    for g in session.exec(select(Group)).all():
        by_rep[g.representative_customer_id].append(g)
    return by_rep


def _account_count(book: MoneyBook, customer: Customer, represented_groups: list[Group]) -> int:
    """Accounts this customer pays for: the ones they own directly, plus every
    member of a group they represent — a representative customer's whole
    reason for existing is to bill that group, so counting only direct
    ownership made a customer who clearly manages a full group show up as
    having "0 accounts", which reads as broken rather than as the deliberate
    "billed via the group, not directly" distinction it actually is (still
    shown separately, correctly, on the customer detail page). Same split the
    balance roll-up uses, so the count and the money always agree."""
    direct = len(book.customer_accounts(customer))
    return direct + sum(len(book.group_members(g)) for g in represented_groups)


def _with_balance(book: MoneyBook, c: Customer, groups_for_c: list[Group],
                  since_book: Optional[MoneyBook] = None) -> CustomerWithBalance:
    return CustomerWithBalance(
        **c.model_dump(),
        # Roll-up of the accounts they own plus the groups they represent —
        # see services.MoneyBook. Reading this customer's own ledger rows
        # instead would both miss group money and double-count it, since a
        # group settle writes the representative's customer_id too.
        balance=book.customer_posted(c),
        net_owed=book.customer_net(c),
        account_count=_account_count(book, c, groups_for_c),
        represented_group_names=[g.name for g in groups_for_c],
        # Window fields for the list pages' date-picker; None = no window.
        balance_since=since_book.customer_posted(c) if since_book else None,
        net_owed_since=since_book.customer_net(c) if since_book else None,
    )


@router.get("", response_model=list[CustomerWithBalance])
def list_customers(
    offset: int = 0,
    limit: Optional[int] = None,
    kind: Optional[str] = None,
    # Archived (soft-deleted) customers are hidden unless asked for.
    include_archived: bool = False,
    # Optional window for the list pages' date-picker — fills each row's
    # balance_since/net_owed_since (same normalization as ledger.get_balance).
    since: Optional[datetime] = None,
    session: Session = Depends(get_session)
):
    book = MoneyBook(session)
    since_book = None
    if since is not None:
        if since.tzinfo is not None:
            since = since.astimezone(timezone.utc).replace(tzinfo=None)
        since_book = MoneyBook(session, since=since)
    stmt = select(Customer)
    if not include_archived:
        stmt = stmt.where(Customer.archived_at.is_(None))
    if kind is not None:
        if kind not in ("individual", "family"):
            raise HTTPException(400, "kind must be 'individual' or 'family'")
        stmt = stmt.where(Customer.kind == kind)
    stmt = stmt.offset(offset)
    if limit is not None:
        stmt = stmt.limit(limit)
    customers = session.exec(stmt).all()
    rep_groups = _represented_groups(session)
    return [_with_balance(book, c, rep_groups.get(c.id, []), since_book=since_book) for c in customers]


@router.post("", response_model=CustomerRead)
def create_customer(body: CustomerCreate, session: Session = Depends(get_session)):
    customer = Customer(**body.model_dump())
    session.add(customer)
    session.commit()
    session.refresh(customer)
    return customer


@router.get("/{customer_id}", response_model=CustomerWithBalance)
def get_customer(customer_id: int, session: Session = Depends(get_session)):
    customer = session.get(Customer, customer_id)
    if not customer:
        raise HTTPException(404, "Customer not found")
    rep_groups = _represented_groups(session)
    return _with_balance(MoneyBook(session), customer, rep_groups.get(customer_id, []))


@router.patch("/{customer_id}", response_model=CustomerRead)
def update_customer(customer_id: int, body: CustomerUpdate, session: Session = Depends(get_session)):
    customer = session.get(Customer, customer_id)
    if not customer:
        raise HTTPException(404, "Customer not found")
    for field, value in body.model_dump(exclude_unset=True).items():
        # An explicit JSON null is "leave it alone" for the columns that can't
        # be NULL — writing it hit the NOT NULL constraint and came back as a
        # misleading «Database integrity error».
        if value is None and field in ("name", "kind", "is_group_rep"):
            continue
        setattr(customer, field, value)
    session.add(customer)
    session.commit()
    session.refresh(customer)
    return customer


# Owed amounts below this many Toman are rounding dust, not a debt that should
# block removing a customer.
ARCHIVE_DEBT_TOLERANCE = 1.0


@router.delete("/{customer_id}", response_model=CustomerRead)
def archive_customer(customer_id: int, session: Session = Depends(get_session)):
    """Remove a customer from the lists WITHOUT touching any history (soft
    delete). Refused — with a reason the operator can act on — while the
    customer still has live accounts, represents a group, is linked to a shop
    user, or has a non-zero balance: hiding money someone owes (or is owed)
    must never be a side effect of tidying the list."""
    customer = session.get(Customer, customer_id)
    if not customer:
        raise HTTPException(404, "Customer not found")
    if customer.archived_at is not None:
        return customer
    live = session.exec(select(Account).where(Account.customer_id == customer_id, Account.deleted_at.is_(None))).all()
    if live:
        names = "، ".join(a.marzban_username for a in live[:5])
        raise HTTPException(409, f"این مشتری هنوز {len(live)} اکانت فعال دارد ({names}). اول اکانت‌ها را حذف یا به مشتری دیگری منتقل کنید.")
    groups = [g.name for g in session.exec(select(Group).where(Group.representative_customer_id == customer_id)).all()]
    if groups:
        raise HTTPException(409, f"این مشتری نمایندهٔ گروه «{'، '.join(groups)}» است. اول نمایندهٔ گروه را عوض کنید.")
    if customer.shop_user_id is not None:
        raise HTTPException(409, "این مشتری به ربات فروش وصل است. اول اتصال ربات را قطع کنید.")
    net = MoneyBook(session).customer_net(customer)
    if abs(net) > ARCHIVE_DEBT_TOLERANCE:
        word = "بدهکار است" if net > 0 else "طلبکار است"
        raise HTTPException(409, f"این مشتری {abs(net):,.0f} تومان {word}. اول تسویه کنید، بعد حذف کنید.")
    customer.archived_at = datetime.utcnow()
    session.add(customer)
    session.commit()
    session.refresh(customer)
    return customer


@router.post("/{customer_id}/restore", response_model=CustomerRead)
def restore_customer(customer_id: int, session: Session = Depends(get_session)):
    customer = session.get(Customer, customer_id)
    if not customer:
        raise HTTPException(404, "Customer not found")
    customer.archived_at = None
    session.add(customer)
    session.commit()
    session.refresh(customer)
    return customer


@router.get("/{customer_id}/accounts", response_model=list[AccountRow])
def get_customer_accounts(customer_id: int, session: Session = Depends(get_session)):
    if not session.get(Customer, customer_id):
        raise HTTPException(404, "Customer not found")
    accounts = session.exec(select(Account).where(Account.customer_id == customer_id)).all()
    return enrich_accounts(session, accounts)
