import logging
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlmodel import Session, select

from app.auth import require_auth
from app.db import get_session
from app.marzban_client import MarzbanAuthError, MarzbanUnavailable, marzban_client
from app.models import Account, AccountEvent, BillingMode, Customer, Group, LedgerEntry, LedgerSource, LedgerType, RateChange, utcnow
from app.payg_shape import PaygShapeRejected, apply_payg_shape_in_marzban
from app.schemas import AccountRow, GroupCreate, GroupRead, GroupSettleRequest, GroupUpdate, GroupWithBalance, InvoiceLine
from app.services import (
    MoneyBook,
    PAYG_DEFAULT_DATA_LIMIT_GB,
    account_posted_balance,
    attributable_consumed_gb,
    bill_prepay_package_on_payg_entry,
    billable_bytes,
    cancel_pending_queued_plan,
    effective_rate,
    enrich_accounts,
    group_only_posted_balance,
    neutralize_billed_baseline,
    roll_payg_baseline_after_reset,
    roll_usage_baseline_on_payg_entry,
    serialise_billing,
    snapshot_prepay_package_due,
    sync_marzban_fields,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/groups", tags=["groups"], dependencies=[Depends(require_auth)])


def _invoice_lines(session: Session, accounts: list[Account], group: Group) -> list[InvoiceLine]:
    """Each account's own rate wins, then the group's rate, then the
    dashboard-wide default (see services.effective_rate) — this is how a
    per-account discount (or markup) within a group works, and how a global
    default rate actually reaches group billing instead of only standalone
    accounts. Billable volume is the GROUP's mode for every member,
    regardless of that member's own billing_mode field (see
    services.billable_bytes / services.effective_billing_mode) — payg bills
    usage since the last settle, prepay bills each member's package
    (data_limit) itself."""
    lines = []
    for a in accounts:
        billable_gb = billable_bytes(a, group.billing_mode) / (1024**3)
        rate = effective_rate(session, a, group)
        lines.append(
            InvoiceLine(
                account_id=a.id,
                marzban_username=a.marzban_username,
                billable_gb=round(billable_gb, 3),
                rate_per_gb=rate,
                amount=round(billable_gb * rate, 2),
            )
        )
    return lines


def _with_balance(session: Session, g: Group, book: Optional[MoneyBook] = None,
                  since_book: Optional[MoneyBook] = None) -> GroupWithBalance:
    book = book or MoneyBook(session)
    accounts = book.group_members(g)
    lines = _invoice_lines(session, accounts, g)

    # last_settled_at/created_at round-trip through SQLite as naive even though
    # utcnow() produces an aware datetime (same quirk noted throughout this
    # codebase) — stay naive-UTC here too.
    now = utcnow().replace(tzinfo=None)
    cycle_start = g.last_settled_at or g.created_at
    next_due_at = cycle_start + timedelta(days=g.billing_cycle_days)

    return GroupWithBalance(
        **g.model_dump(),
        # Every figure below is a roll-up of this group's members (see
        # MoneyBook), so the header can never disagree with the member rows
        # printed underneath it — which it did when the group re-queried its
        # own total independently: a member's payment landed in the group's
        # pool while the matching charge sat elsewhere, and the group showed
        # itself as a creditor while every member still owed money.
        balance=book.group_posted(g),
        net_owed=book.group_net(g),
        account_count=len(accounts),
        # Real cumulative total (lifetime_used_traffic), NOT Marzban's own
        # used_traffic counter — that counter resets whenever Marzban applies a
        # data_limit reset for an account, independent of anything we track, so
        # summing it could (and did) come out LOWER than current_cycle_used_bytes
        # below, which is nonsensical for a figure labeled "lifetime": lifetime
        # must always be >= usage-since-our-last-settle by definition.
        total_used_traffic=sum(a.lifetime_used_traffic for a in accounts),
        current_cycle_used_bytes=sum(round(line.billable_gb * 1024**3) for line in lines),
        pending_amount=book.group_pending(g),
        next_due_at=next_due_at,
        # payg only: prepay is billed manually whenever a package is sold, not
        # on a recurring elapsed-time schedule, so billing_cycle_days has no
        # real meaning for it — same gate reports.py's own is_due already
        # uses, kept in sync here so this field can't read "due" for a
        # billing mode that doesn't have a due date at all.
        is_due=g.billing_mode == BillingMode.payg and next_due_at <= now,
        # Window fields for the list pages' date-picker; None = no window.
        balance_since=since_book.group_posted(g) if since_book else None,
        net_owed_since=since_book.group_net(g) if since_book else None,
    )


@router.get("", response_model=list[GroupWithBalance])
def list_groups(
    offset: int = 0,
    limit: Optional[int] = None,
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
    stmt = select(Group).offset(offset)
    if limit is not None:
        stmt = stmt.limit(limit)
    groups = session.exec(stmt).all()
    return [_with_balance(session, g, book, since_book=since_book) for g in groups]


@router.post("", response_model=GroupRead)
def create_group(body: GroupCreate, session: Session = Depends(get_session)):
    """
    Create a new group and assign it a representative customer.

    Args:
        body (GroupCreate): The group creation payload containing the name and representative_customer_id.
        session (Session): Database session.

    Raises:
        HTTPException(404): If the provided representative_customer_id does not exist.

    Returns:
        GroupRead: The created group.
    """
    if not session.get(Customer, body.representative_customer_id):
        raise HTTPException(404, "representative_customer_id not found")
    group = Group(**body.model_dump())
    try:
        session.add(group)
        session.commit()
        session.refresh(group)
    except Exception:
        session.rollback()
        raise
    return group


@router.get("/{group_id}", response_model=GroupWithBalance)
def get_group(group_id: int, session: Session = Depends(get_session)):
    """
    Retrieve details for a specific group, including balance and billing info.

    Args:
        group_id (int): The ID of the group to retrieve.
        session (Session): Database session.

    Raises:
        HTTPException(404): If the group does not exist.

    Returns:
        GroupWithBalance: The group with aggregated financial and usage balance data.
    """
    group = session.get(Group, group_id)
    if not group:
        raise HTTPException(404, "Group not found")
    return _with_balance(session, group)


@router.patch("/{group_id}", response_model=GroupRead)
@serialise_billing
async def update_group(group_id: int, body: GroupUpdate, session: Session = Depends(get_session), operator: str = Depends(require_auth)):
    group = session.get(Group, group_id)
    if not group:
        raise HTTPException(404, "Group not found")
    old_rate = group.rate_per_gb
    old_mode = group.billing_mode
    changes = body.model_dump(exclude_unset=True)
    # prepay->payg: measure every live member's un-invoiced package at the OLD
    # group rate/mode BEFORE the group changes (see snapshot_prepay_package_due)
    # — otherwise the flip erases what each member owes for the package.
    package_dues: dict[int, Optional[dict]] = {}
    if "billing_mode" in changes and old_mode == BillingMode.prepay and changes["billing_mode"] == BillingMode.payg:
        for member in session.exec(
            select(Account).where(Account.group_id == group.id, Account.deleted_at.is_(None))
        ).all():
            package_dues[member.id] = snapshot_prepay_package_due(session, member)
    for field, value in changes.items():
        setattr(group, field, value)
    try:
        session.add(group)
        if "rate_per_gb" in changes and old_rate != group.rate_per_gb:
            # Structured audit trail for the rate (see models.RateChange) —
            # a group rate change affects every member's next invoice, so
            # "what was it before?" has to be answerable.
            session.add(RateChange(
                scope="group",
                group_id=group.id,
                old_rate=old_rate,
                new_rate=group.rate_per_gb,
                created_by=operator,
            ))
        # Mode-flip guard (see docs/DECISIONS.md D21): every member's
        # effective billing mode IS the group's (services.effective_billing_mode
        # — the group always wins), so a group flipping payg→prepay flips all
        # of them at once, and prepay's billable_bytes
        # (data_limit - billed_data_limit) suddenly reads a billed_data_limit
        # that payg never kept current — on payg-standard-shaped members that
        # is a stale prepay leftover under a 300GB Marzban cap, i.e. hundreds
        # of GB of phantom "sold but uninvoiced" package debt per member.
        # billed_data_limit itself is only dangerous in the payg→prepay
        # direction (prepay→payg leaves it inert). usage_baseline is the
        # OTHER half, live the moment a flip lands on payg -- guarded in the
        # elif branch below (2026-10-20; this comment used to say the
        # reverse direction "changes nothing", which missed that field
        # entirely). Soft-deleted members are excluded, same as
        # settle_group / get_group_accounts.
        if "billing_mode" in changes and old_mode == BillingMode.payg and group.billing_mode == BillingMode.prepay:
            members = session.exec(
                select(Account).where(Account.group_id == group.id, Account.deleted_at.is_(None))
            ).all()
            for member in members:
                neutralize_billed_baseline(
                    session,
                    member,
                    reason=f"group {group.id} ({group.name}) billing_mode flipped payg->prepay",
                    created_by=operator,
                )
        # 2026-10-20 fix: the comment above used to claim "prepay->payg
        # changes nothing" -- true for billed_data_limit, but every member's
        # usage_baseline stays wherever it was (0 by default, untouched
        # while prepay), so the next payg settle for the group reads each
        # member's used_traffic - usage_baseline as brand-new debt for
        # usage already paid for under their prepay package. Also cancel
        # any pending QueuedPlan per member -- a plan auto-queued while a
        # member was still prepay must not survive into the group's new
        # payg life (same cleanup update_billing/update_relationship do).
        elif "billing_mode" in changes and old_mode == BillingMode.prepay and group.billing_mode == BillingMode.payg:
            members = session.exec(
                select(Account).where(Account.group_id == group.id, Account.deleted_at.is_(None))
            ).all()
            reason = f"group {group.id} ({group.name}) billing_mode flipped prepay->payg"
            for member in members:
                try:
                    shape_applied = await apply_payg_shape_in_marzban(member)
                except (ValueError, MarzbanUnavailable, MarzbanAuthError, PaygShapeRejected) as exc:
                    # Per-member isolation (AGENTS.md §4.5): a failure on member k
                    # cannot roll back Marzban changes already applied on 1..k-1,
                    # and must not leave this member's package debt / baseline un-closed.
                    logger.warning(
                        "Failed to apply PAYG shape for %s during group %s flip: %s",
                        member.marzban_username, group.id, exc,
                    )
                    session.add(AccountEvent(
                        account_id=member.id,
                        action="payg_shape_failed",
                        detail=f"Failed to apply payg shape in Marzban ({reason}): {exc}",
                        created_by=operator,
                    ))
                else:
                    if shape_applied:
                        session.add(AccountEvent(
                            account_id=member.id,
                            action="payg_shape_applied",
                            detail=f"payg shape applied: expire cleared, data_limit -> {PAYG_DEFAULT_DATA_LIMIT_GB:g}GB ({reason})",
                            created_by=operator,
                        ))
                bill_prepay_package_on_payg_entry(
                    session, member, package_dues.get(member.id),
                    reason=reason,
                    created_by=operator,
                )
                roll_usage_baseline_on_payg_entry(
                    session,
                    member,
                    reason=reason,
                    created_by=operator,
                )
                cancel_pending_queued_plan(session, member.id)
        session.commit()
        session.refresh(group)
    except Exception:
        session.rollback()
        raise
    return group


@router.get("/{group_id}/accounts", response_model=list[AccountRow])
def get_group_accounts(group_id: int, session: Session = Depends(get_session)):
    if not session.get(Group, group_id):
        raise HTTPException(404, "Group not found")
    accounts = session.exec(select(Account).where(Account.group_id == group_id, Account.deleted_at.is_(None))).all()
    return enrich_accounts(session, accounts)


@router.get("/{group_id}/invoice")
def get_group_invoice(group_id: int, session: Session = Depends(get_session)):
    """Usage-based invoice preview for the current, not-yet-settled cycle:
    each member account's usage since the group's last settlement (used_traffic
    minus that account's usage_baseline — Marzban's own "current usage" figure,
    matching what the operator sees in Marzban directly), times its effective
    rate. Purely a read — use POST /{group_id}/settle to actually charge it and
    roll the cycle forward."""
    group = session.get(Group, group_id)
    if not group:
        raise HTTPException(404, "Group not found")

    accounts = session.exec(select(Account).where(Account.group_id == group_id, Account.deleted_at.is_(None))).all()
    lines = _invoice_lines(session, accounts, group)
    return {
        "group_id": group_id,
        "rate_per_gb": group.rate_per_gb or 0,
        "cycle_started_at": group.last_settled_at,
        "lines": lines,
        "total_amount": round(sum(line.amount for line in lines), 2),
    }


@router.post("/{group_id}/settle")
@serialise_billing
async def settle_group(group_id: int, body: GroupSettleRequest = GroupSettleRequest(), session: Session = Depends(get_session), operator: str = Depends(require_auth)):
    """
    Settle the group's current billing cycle.

    Charges the current cycle's total amount (usage-based for payg,
    package-based for prepay — see services.billable_bytes) against the
    group's representative customer, then rolls every member account's
    billing baseline forward so the next cycle starts from zero billable
    amount.

    Posts ONE charge PER MEMBER (each attributed to that member's own
    account_id via its line in _invoice_lines), not a single pooled entry
    for the whole group — so a payment recorded later against one specific
    member nets against THAT member's own share, not the group's shared total.
    The group's own aggregate balance is unaffected either way: it's still
    the sum of every entry carrying its group_id, attributed or not.

    This POSTS A CHARGE, not a payment record — pass mark_paid=True when the
    representative customer is paying in the same moment, to also post a
    matching credit per member so each member's balance nets back to 0
    (settled) instead of showing as still owed.

    For a payg group, this also resets every member's actual usage in
    Marzban (not just the local billing baseline) — same reasoning as
    settle_account. Attempted per member and never allowed to block the
    charge from posting: a member whose Marzban call fails still gets
    charged and its local baseline rolled forward from whatever
    used_traffic already is (same fallback /reset-cycle uses), reported
    back via `failed_resets` instead of silently dropped. Deliberately NOT
    all-or-nothing — a Marzban reset that already succeeded for one member
    is a real, irreversible side effect that can't be undone by aborting
    the rest of this request, so aborting on a later member's failure would
    mean that earlier member's usage got wiped for free with no charge
    posted to match.

    Args:
        group_id (int): The ID of the group to settle.
        body (GroupSettleRequest): The settlement request, containing options like mark_paid.
        session (Session): Database session.

    Raises:
        HTTPException(404): If the group does not exist.

    Returns:
        dict: A summary containing group_id, charged_amount, settled_at, and individual lines.

    Direct (non-HTTP) callers — the monthly payg job is one — MUST pass an
    explicit `operator` identity: the Depends(require_auth) default only
    resolves on the FastAPI path. Without it, the raw Depends object would
    reach created_by and blow up at commit time, rolling back the whole
    settlement. The guard below turns that into a loud, immediate error.
    """
    if not isinstance(operator, str):
        raise RuntimeError(
            "settle_group called directly without an explicit operator — "
            "pass operator='system:<job>' (the Depends() default is HTTP-only)")
    group = session.exec(select(Group).with_for_update().where(Group.id == group_id)).first()
    if not group:
        raise HTTPException(404, "Group not found")

    # Soft-deleted (see models.py's Account.deleted_at) member accounts are
    # excluded — a delegate-deleted account no longer has a live Marzban
    # user to reset, so settling it would fail every cycle forever otherwise.
    accounts = session.exec(
        select(Account).with_for_update().where(Account.group_id == group_id, Account.deleted_at.is_(None))
    ).all()
    lines = _invoice_lines(session, accounts, group)
    total_amount = round(sum(line.amount for line in lines), 2)

    now = utcnow()
    cycle_note = (
        f"Package settlement for cycle ending {now.date().isoformat()}"
        if group.billing_mode == BillingMode.prepay
        else f"Usage settlement for cycle ending {now.date().isoformat()}"
    )
    # Read every prior balance BEFORE adding any entry below: these issue
    # SELECTs, which autoflush pending adds, so reading inside the loop would
    # start folding in charges just posted.
    prior_balances: dict[int, float] = {}
    prior_group_only = 0.0
    if body.mark_paid:
        for line in lines:
            prior_balances[line.account_id] = account_posted_balance(session, line.account_id)
        prior_group_only = group_only_posted_balance(session, group.id)

    # Attempted BEFORE any DB write, same as settle_account — but per member
    # rather than all-or-nothing (see docstring): a reset that already
    # landed in Marzban for one member can't be rolled back by aborting the
    # rest of this request.
    marzban_responses: dict[int, dict] = {}
    failed_resets: list[str] = []
    if group.billing_mode == BillingMode.payg:
        for a in accounts:
            try:
                marzban_responses[a.id] = await marzban_client.reset_user(a.marzban_username)
            except (ValueError, MarzbanUnavailable, MarzbanAuthError) as exc:
                failed_resets.append(f"{a.marzban_username}: {exc}")

    paid_note = f"Payment received at settlement ({now.date().isoformat()})"
    # GB attribution per member, computed BEFORE any state changes (the payg
    # branch rolls baselines further down, and prepay's helper reads the
    # meter's current accrual — see attributable_consumed_gb). Keyed by the
    # line's account so the charge loop below stays a plain add.
    gb_by_account: dict[int, tuple[float, float, float]] = {}
    for line in lines:
        member = next(a for a in accounts if a.id == line.account_id)
        consumed_gb = (
            round(line.billable_gb, 3)
            if group.billing_mode == BillingMode.payg
            else attributable_consumed_gb(session, member)
        )
        gb_by_account[line.account_id] = (
            round(line.billable_gb, 3),
            consumed_gb,
            round(consumed_gb * line.rate_per_gb, 2),
        )
    try:
        for line in lines:
            if line.amount > 0:
                session.add(
                    LedgerEntry(
                        type=LedgerType.charge,
                        amount=line.amount,
                        customer_id=group.representative_customer_id,
                        group_id=group.id,
                        account_id=line.account_id,
                        note=cycle_note,
                        source=LedgerSource.web,
                        date=now,
                        gb_amount=gb_by_account[line.account_id][0],
                        consumed_gb=gb_by_account[line.account_id][1],
                        consumed_amount=gb_by_account[line.account_id][2],
                        created_by=operator,
                    )
                )
            if body.mark_paid:
                # Per member, credit whatever that member still OWES once this
                # charge lands — which is NOT the same as the charge itself:
                #  - a member who already paid individually must not be credited
                #    twice (their credit is attributed to their own account_id),
                #  - a member carrying unpaid debt from an earlier cycle must
                #    still be cleared even when this cycle adds nothing, or
                #    "payment received" would silently do nothing while the
                #    dialog's preview promised a settled balance.
                # pay_scope="prior_only": see AccountSettleRequest — this
                # cycle's own charge (line.amount, just posted above) stays
                # outstanding, only what was already owed gets credited.
                prior = prior_balances.get(line.account_id, 0.0)
                credit_amount = round(max(0.0, prior if body.pay_scope == "prior_only" else prior + line.amount), 2)
                if credit_amount > 0:
                    session.add(
                        LedgerEntry(
                            type=LedgerType.credit,
                            amount=credit_amount,
                            customer_id=group.representative_customer_id,
                            group_id=group.id,
                            account_id=line.account_id,
                            note=paid_note,
                            source=LedgerSource.web,
                            created_by=operator,
                        )
                    )

        # Group-level debt with no member to attribute it to (a setup fee, an
        # adjustment) is part of what the representative owes, so paying in full
        # has to clear it too. A pre-existing group-level CREDIT (prior_group_only
        # < 0) is not touched here — it isn't debt from this cycle, and posting a
        # charge to cancel it would erase money the representative is legitimately
        # owed back.
        if body.mark_paid and prior_group_only > 0:
            session.add(
                LedgerEntry(
                    type=LedgerType.credit,
                    amount=round(prior_group_only, 2),
                    customer_id=group.representative_customer_id,
                    group_id=group.id,
                    note=paid_note,
                    source=LedgerSource.web,
                    created_by=operator,
                )
            )

        for a in accounts:
            if group.billing_mode == BillingMode.payg:
                marzban_user = marzban_responses.get(a.id)
                if marzban_user is not None:
                    sync_marzban_fields(a, marzban_user)
                    roll_payg_baseline_after_reset(a, now)
                    a.last_synced_at = now
                    session.add(AccountEvent(
                        account_id=a.id,
                        action="settle_reset",
                        detail="Usage reset via group settle",
                        created_by=operator,
                    ))
                else:
                    # Marzban reset failed for this member (see
                    # failed_resets) — still roll the local baseline from
                    # whatever used_traffic already is, so this member's
                    # cycle still closes; the charge above already billed
                    # for everything up to that value regardless.
                    a.usage_baseline = a.used_traffic
                    a.usage_baseline_at = now
            else:
                a.billed_data_limit = a.data_limit or 0
                session.add(AccountEvent(
                    account_id=a.id,
                    action="settle_reset",
                    detail="Package marked billed via group settle",
                    created_by=operator,
                ))
            session.add(a)

        group.last_settled_at = now
        session.add(group)
        session.commit()
    except Exception:
        session.rollback()
        raise

    return {"group_id": group_id, "charged_amount": total_amount, "settled_at": now, "lines": lines, "failed_resets": failed_resets}


@router.post("/{group_id}/members/{account_id}/settle")
@serialise_billing
async def settle_group_member(
    group_id: int,
    account_id: int,
    body: GroupSettleRequest = GroupSettleRequest(),
    session: Session = Depends(get_session),
    operator: str = Depends(require_auth),
):
    """Same billing math as /settle, scoped to exactly one member — for
    recording that THIS member paid without waiting for (or forcing) the
    whole group's cycle to close. A standalone account settles itself via
    /api/accounts/{id}/settle; a grouped account has no equivalent of its
    own, which meant a group member who paid individually — before the rest
    of the group was ready to settle — had no way to be marked paid except a
    manual "New debt/credit" entry with a hand-typed amount.

    Charges THIS account's own invoice line only, attributed exactly like a
    full-group settle attributes each of its lines (customer_id = the
    group's representative, group_id = this group, account_id = this
    member), so it shows up in the group's own settlement history the same
    way a full-group settle would. Rolls forward only this account's own
    baseline (usage_baseline for payg, billed_data_limit for prepay) —
    every other member, and group.last_settled_at, are untouched. The
    group's cycle stays open until /settle (or this endpoint, called once
    per remaining member) closes it for everyone.

    For a payg group, also resets this member's actual usage in Marzban —
    see settle_account for why prepay is untouched. Just one account, so
    (unlike the full-group /settle) a Marzban failure here aborts cleanly
    before any charge is posted, same as settle_account.
    """
    if not isinstance(operator, str):
        # Same guard as settle_account: a direct caller forgetting operator=
        # would otherwise reach created_by and fail at commit time.
        raise RuntimeError(
            "settle_group_member called directly without an explicit operator — "
            "pass operator='system:<job>' (the Depends() default is HTTP-only)")
    group = session.get(Group, group_id)
    if not group:
        raise HTTPException(404, "Group not found")
    account = session.get(Account, account_id)
    if not account or account.group_id != group_id or account.deleted_at is not None:
        raise HTTPException(404, "This account is not a member of this group")

    line = _invoice_lines(session, [account], group)[0]

    now = utcnow()
    cycle_note = (
        f"Package settlement for cycle ending {now.date().isoformat()}"
        if group.billing_mode == BillingMode.prepay
        else f"Usage settlement for cycle ending {now.date().isoformat()}"
    )

    # Read BEFORE adding the charge below: this issues a SELECT, which
    # autoflushes pending adds, so reading afterwards would already include
    # the charge and make the intent of this number ambiguous.
    prior_balance = 0.0
    if body.mark_paid:
        prior_balance = account_posted_balance(session, account.id)

    marzban_user = None
    if group.billing_mode == BillingMode.payg:
        try:
            marzban_user = await marzban_client.reset_user(account.marzban_username)
        except ValueError as exc:
            raise HTTPException(400, f"Marzban rejected this reset: {exc}")
        except (MarzbanUnavailable, MarzbanAuthError) as exc:
            raise HTTPException(502, str(exc))

    try:
        if line.amount > 0:
            consumed_gb = (
                round(line.billable_gb, 3)
                if group.billing_mode == BillingMode.payg
                else attributable_consumed_gb(session, account)
            )
            session.add(
                LedgerEntry(
                    type=LedgerType.charge,
                    amount=line.amount,
                    customer_id=group.representative_customer_id,
                    group_id=group.id,
                    account_id=account.id,
                    note=cycle_note,
                    source=LedgerSource.web,
                    date=now,
                    # Same GB attribution as the whole-group settle above:
                    # payg's bill IS its consumption; prepay attributes only
                    # the accrued slice no earlier charge already took.
                    gb_amount=round(line.billable_gb, 3),
                    consumed_gb=consumed_gb,
                    consumed_amount=round(consumed_gb * line.rate_per_gb, 2),
                    created_by=operator,
                )
            )
        if body.mark_paid:
            # pay_scope="prior_only": see AccountSettleRequest.
            credit_amount = round(max(0.0, prior_balance if body.pay_scope == "prior_only" else prior_balance + line.amount), 2)
            if credit_amount > 0:
                session.add(
                    LedgerEntry(
                        type=LedgerType.credit,
                        amount=credit_amount,
                        customer_id=group.representative_customer_id,
                        group_id=group.id,
                        account_id=account.id,
                        note=f"Payment received at settlement ({now.date().isoformat()})",
                        source=LedgerSource.web,
                        created_by=operator,
                    )
                )

        if group.billing_mode == BillingMode.payg:
            sync_marzban_fields(account, marzban_user)
            roll_payg_baseline_after_reset(account, now)
            account.last_synced_at = now
            session.add(AccountEvent(
                account_id=account.id,
                action="settle_reset",
                detail=f"Usage reset via member settle (charged {line.amount:g})",
                created_by=operator,
            ))
        else:
            account.billed_data_limit = account.data_limit or 0
            session.add(AccountEvent(
                account_id=account.id,
                action="settle_reset",
                detail=f"Package marked billed via member settle (charged {line.amount:g})",
                created_by=operator,
            ))
        session.add(account)
        session.commit()
    except Exception:
        session.rollback()
        raise

    return {"group_id": group_id, "account_id": account_id, "charged_amount": line.amount, "settled_at": now}


@router.post("/{group_id}/reset-cycle")
@serialise_billing
async def reset_group_cycle(group_id: int, session: Session = Depends(get_session), operator: str = Depends(require_auth)):
    """Same as /settle EXCEPT it never posts a ledger charge — rolls every
    member's usage_baseline forward and starts a new cycle as if payment was
    already collected some other way (cash, a manual "New debt/credit" entry
    recorded separately, etc.). Without this, the only way to close out a
    cycle was to charge the computed pending amount, which double-bills a
    group whose members already paid outside the ledger.

    PAYG GROUPS ONLY (guarded since 2026-09-29): on a prepay group the same
    gesture would mark packages billed with no charge and zero meters — see
    the guard below for the money-safe prepay paths instead.

    Also resets each member's live usage counter in Marzban: once a cycle is
    paid for, there's no reason its usage should keep counting against the
    next one. This is attempted per member and never allowed to block the
    cycle from closing — a member whose Marzban call fails still gets its
    local baseline rolled forward (the core guarantee of this endpoint), just
    without a fresh Marzban-reported snapshot; the failure is reported back
    in `failed_resets` instead of silently dropped, and can be retried later
    via that account's own /reset. Deliberately NOT all-or-nothing: aborting
    the whole group on one member's failure would leave any member reset
    before it stuck in Marzban (that call already happened, for real, and
    can't be undone by rolling back this transaction) while the rest of the
    group never got its cycle closed at all."""
    group = session.get(Group, group_id)
    if not group:
        raise HTTPException(404, "Group not found")

    # 2026-09-29 checklist (area 2.6): on a PREPAY group this endpoint used
    # to run its generic "close the cycle, collect nothing" path — which
    # marked every member's package fully billed with NO charge posted AND
    # zeroed their live meters (DOMAIN §3's forbidden direction twice over:
    # unsold inventory marked invoiced, plus a free second allowance).
    # Red-tested damage before this guard: pending 100,000 -> 0, zero ledger
    # rows, meters at 0. Prepay packages have dedicated money-safe paths:
    # settle (charges the package), adjust + bill_added_gb (records a
    # package sold outside the ledger), or the per-account reset for one
    # account. The monthly job only ever calls this shape for payg groups,
    # so the refusal cannot break automation.
    if group.billing_mode != BillingMode.payg:
        raise HTTPException(
            400,
            "reset-cycle only applies to pay-as-you-go groups. For a prepay group, "
            "settle it (that charges the package), or use the account's adjust with "
            "'record a debt' for a package already paid outside the ledger.",
        )

    accounts = session.exec(select(Account).where(Account.group_id == group_id, Account.deleted_at.is_(None))).all()
    lines = _invoice_lines(session, accounts, group)

    now = utcnow()
    failed_resets: list[str] = []
    try:
        for a in accounts:
            try:
                marzban_user = await marzban_client.reset_user(a.marzban_username)
            except Exception as exc:
                failed_resets.append(f"{a.marzban_username}: {exc}")
                marzban_user = None

            if marzban_user is not None:
                a.used_traffic = marzban_user.get("used_traffic", 0)
                a.lifetime_used_traffic = marzban_user.get("lifetime_used_traffic", a.lifetime_used_traffic)
                a.expire = marzban_user.get("expire", a.expire)
                a.data_limit = marzban_user.get("data_limit", a.data_limit)
                a.status = marzban_user.get("status", a.status)

            # Outside the marzban_user check on purpose: rolling the baseline
            # forward is this endpoint's core guarantee and has to happen for
            # every member, including one whose Marzban reset just failed.
            # Skipping it there would still close the group's cycle
            # (last_settled_at moves below) while leaving that member's usage
            # billable — so the next settle would charge them a second time
            # for a cycle that was already closed.
            if group.billing_mode == BillingMode.payg:
                a.usage_baseline = a.used_traffic
                a.usage_baseline_at = now
            else:
                a.billed_data_limit = a.data_limit or 0
                session.add(AccountEvent(
                    account_id=a.id,
                    action="settle_reset",
                    detail="Package marked billed via group cycle reset (no charge posted)",
                    created_by=operator,
                ))
            session.add(a)

        group.last_settled_at = now
        session.add(group)
        session.commit()
    except Exception:
        session.rollback()
        raise

    return {"group_id": group_id, "reset_at": now, "lines": lines, "failed_resets": failed_resets}
