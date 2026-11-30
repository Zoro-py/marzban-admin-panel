import asyncio
import functools
import threading
from collections import defaultdict
from datetime import datetime
from typing import Optional

from sqlmodel import Session, select

from app.models import Account, AccountEvent, AppSettings, BillingMode, Customer, Group, LedgerEntry, LedgerSource, LedgerType, QueuedPlan, QueuedPlanStatus, ShopOrder, utcnow

# ══════════════════════════════════════════════════════════════ the money model
#
# ONE OWNER PER ENTRY. Every LedgerEntry is owned by exactly one scope,
# resolved in this order:
#
#     account_id set     -> that account's own money
#     else group_id set  -> group-level money not tied to any one member
#     else customer_id   -> customer-level money not tied to any account
#
# The other FK columns are still written and still drive the ledger/history
# views, but they are NEVER summed into a balance. An entry counted at two
# levels at once is precisely how one member's payment could flip their whole
# group into being a creditor: the payment landed in the group's pooled total
# while the matching charge sat somewhere else, so the two never cancelled.
#
# ROLL-UPS ARE SUMS OF THE LEVEL BELOW — never an independent re-query that
# could overlap, miss, or drift:
#
#     account   = its own entries            (+ its uninvoiced usage, for net)
#     group     = Σ members + group-only entries
#     customer  = Σ directly-owned accounts + Σ represented groups
#                 + customer-only entries
#
# Because each level is defined as the sum of the level below it, a group's
# figure can never disagree with the member rows printed underneath it. That
# consistency is the whole point — it is a structural guarantee, not something
# each screen has to remember to reproduce.
#
# Two figures exist at every level and are always shown NETTED, never side by
# side (see AccountRow.net_owed):
#     posted  — already invoiced (real ledger entries)
#     pending — accrued but not yet invoiced
#     net     = posted + pending  ("owes now")
# Settling moves an amount from pending to posted, leaving net unchanged,
# which is correct: formalising a bill doesn't change what someone owes.


def _signed(entry: LedgerEntry) -> float:
    """Charges are positive (they owe us), credits negative (we owe them)."""
    return entry.amount if entry.type == LedgerType.charge else -entry.amount


GbTotals = tuple[Optional[float], Optional[float], Optional[float], Optional[float]]
"""(gb_charged, gb_consumed, charged_amount, consumed_amount) for one scope:
GB billed / GB consumed / gross Toman billed / Toman value of the consumed
GB. Each component is None when no charge row in scope carries it — None
means "unknown", never zero (rows predating GB tracking, or money-only
manual entries, are excluded from the GB/derived sums but still count
toward charged_amount, which is plain money)."""


ChargeMeta = tuple[int, int, float]
"""(charge_count, charge_count_with_gb, amount_of_charges_with_gb) for one
scope/window. Exists because gb_charged only sums the rows that CARRY a GB
figure while charged_amount sums every charge — printed side by side
(«5 GB charged (200,000 T)») they read as one quantity when they are not. The
counts and the money of the GB-carrying rows let a caller say how much of the
window the GB figure actually covers."""


def _merge_meta(a: ChargeMeta, b: ChargeMeta) -> ChargeMeta:
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _merge_opt(total: Optional[float], value: Optional[float]) -> Optional[float]:
    """None-propagating addition for optional money/GB figures: unknown +
    unknown stays unknown, but a known figure among unknowns is still worth
    showing."""
    if value is None:
        return total
    return value if total is None else total + value


def _merge_gb(a: GbTotals, b: GbTotals) -> GbTotals:
    return (
        _merge_opt(a[0], b[0]),
        _merge_opt(a[1], b[1]),
        _merge_opt(a[2], b[2]),
        _merge_opt(a[3], b[3]),
    )


class MoneyBook:
    """Answers "what does X owe right now" for accounts, groups and customers
    off a single consistent snapshot.

    Built once per request and passed around, so every figure on a page comes
    from the same read — two numbers on the same screen cannot disagree
    because one of them was computed a query later than the other.
    """

    def __init__(self, session: Session, *, since: Optional[datetime] = None):
        """`since`, when given, restricts every `*_posted` figure to
        LedgerEntry rows dated on or after it — "what do they owe FROM this
        date forward" (e.g. since their last payment), not all-time. Applied
        once here, at the SQL aggregation level, so every posted-balance
        method below (account/group/customer) automatically respects it
        without each needing its own date-filtering logic. `*_pending` is
        deliberately UNAFFECTED — it's a live "right now" figure read off
        Marzban's current usage snapshot, not ledger history, so "since" has
        no meaning for it. The same split applies to the GB totals: gb
        posted figures respect `since`, gb_pending does not. The
        gross-credit accessors (account/group/customer_credits) ride the
        very same filtered statements as the posted balances, so a payment
        is counted into a window on exactly the same boundary that nets it
        out of the balance."""
        self.session = session
        self._accounts = session.exec(select(Account)).all()
        self._groups = {g.id: g for g in session.exec(select(Group)).all()}

        # Each entry bucketed exactly once, by its single owning scope.
        self._posted_by_account: dict[int, float] = defaultdict(float)
        self._posted_group_only: dict[int, float] = defaultdict(float)
        self._posted_customer_only: dict[int, float] = defaultdict(float)
        # Gross credits (payments) per scope — same rows, same `since` filter,
        # kept separate from the netted balances above so a settle+payment
        # pair can be displayed as "charged X / credited X" instead of the
        # payment silently disappearing into the net. None-propagating via
        # .get(): a scope with no credit row in the window reports None, not 0.
        self._credits_by_account: dict[int, float] = defaultdict(float)
        self._credits_group_only: dict[int, float] = defaultdict(float)
        self._credits_customer_only: dict[int, float] = defaultdict(float)
        from sqlmodel import func

        # Every sum below reads only LIVE (never-voided) entries — a voided
        # row (models.LedgerEntry's void block) is history, not money. The
        # condition rides every statement in this constructor so no accessor
        # can accidentally see a voided row.
        _live = LedgerEntry.voided_at.is_(None)
        # Sum by account_id where account_id is not null
        stmt_acc = select(LedgerEntry.account_id, LedgerEntry.type, func.sum(LedgerEntry.amount)).where(_live, LedgerEntry.account_id.is_not(None)).group_by(LedgerEntry.account_id, LedgerEntry.type)
        # Sum by group_id where account_id is null and group_id is not null
        stmt_grp = select(LedgerEntry.group_id, LedgerEntry.type, func.sum(LedgerEntry.amount)).where(_live, LedgerEntry.account_id.is_(None), LedgerEntry.group_id.is_not(None)).group_by(LedgerEntry.group_id, LedgerEntry.type)
        # Sum by customer_id where account_id is null and group_id is null and customer_id is not null
        stmt_cust = select(LedgerEntry.customer_id, LedgerEntry.type, func.sum(LedgerEntry.amount)).where(_live, LedgerEntry.account_id.is_(None), LedgerEntry.group_id.is_(None), LedgerEntry.customer_id.is_not(None)).group_by(LedgerEntry.customer_id, LedgerEntry.type)
        if since is not None:
            stmt_acc = stmt_acc.where(LedgerEntry.date >= since)
            stmt_grp = stmt_grp.where(LedgerEntry.date >= since)
            stmt_cust = stmt_cust.where(LedgerEntry.date >= since)

        for acc_id, l_type, total in session.exec(stmt_acc).all():
            self._posted_by_account[acc_id] += total if l_type == LedgerType.charge else -total
            if l_type == LedgerType.credit:
                self._credits_by_account[acc_id] += total
        for grp_id, l_type, total in session.exec(stmt_grp).all():
            self._posted_group_only[grp_id] += total if l_type == LedgerType.charge else -total
            if l_type == LedgerType.credit:
                self._credits_group_only[grp_id] += total
        for cust_id, l_type, total in session.exec(stmt_cust).all():
            self._posted_customer_only[cust_id] += total if l_type == LedgerType.charge else -total
            if l_type == LedgerType.credit:
                self._credits_customer_only[cust_id] += total

        # GB + gross-charge totals ride the same three buckets and the same
        # `since` filter as the money above — but only CHARGE rows (a payment
        # zeroes debt, it doesn't un-sell data), and NULL gb_amount /
        # consumed_gb (rows predating GB tracking, or money-only manual
        # entries) are EXCLUDED from the GB sums rather than counted as zero:
        # a window whose charges all predate the field must read "unknown",
        # not a lying 0. charged_amount is plain money — every charge counts
        # toward it even when its GB is unknown.
        self._gb_by_account: dict[int, GbTotals] = {}
        self._gb_group_only: dict[int, GbTotals] = {}
        self._gb_customer_only: dict[int, GbTotals] = {}
        gb_specs = (
            (
                select(
                    LedgerEntry.account_id,
                    func.sum(LedgerEntry.gb_amount),
                    func.sum(LedgerEntry.consumed_gb),
                    func.sum(LedgerEntry.amount),
                    func.sum(LedgerEntry.consumed_amount),
                )
                .where(LedgerEntry.account_id.is_not(None), LedgerEntry.type == LedgerType.charge)
                .group_by(LedgerEntry.account_id),
                self._gb_by_account,
            ),
            (
                select(
                    LedgerEntry.group_id,
                    func.sum(LedgerEntry.gb_amount),
                    func.sum(LedgerEntry.consumed_gb),
                    func.sum(LedgerEntry.amount),
                    func.sum(LedgerEntry.consumed_amount),
                )
                .where(LedgerEntry.account_id.is_(None), LedgerEntry.group_id.is_not(None), LedgerEntry.type == LedgerType.charge)
                .group_by(LedgerEntry.group_id),
                self._gb_group_only,
            ),
            (
                select(
                    LedgerEntry.customer_id,
                    func.sum(LedgerEntry.gb_amount),
                    func.sum(LedgerEntry.consumed_gb),
                    func.sum(LedgerEntry.amount),
                    func.sum(LedgerEntry.consumed_amount),
                )
                .where(LedgerEntry.account_id.is_(None), LedgerEntry.group_id.is_(None), LedgerEntry.customer_id.is_not(None), LedgerEntry.type == LedgerType.charge)
                .group_by(LedgerEntry.customer_id),
                self._gb_customer_only,
            ),
        )
        for stmt, bucket in gb_specs:
            stmt = stmt.where(_live)
            if since is not None:
                stmt = stmt.where(LedgerEntry.date >= since)
            for scope_id, gb_c, gb_u, amt, amt_u in session.exec(stmt).all():
                bucket[scope_id] = (gb_c, gb_u, amt, amt_u)

        # Charge counts per scope/window — see ChargeMeta.
        from sqlalchemy import case
        self._meta_by_account: dict[int, ChargeMeta] = {}
        self._meta_group_only: dict[int, ChargeMeta] = {}
        self._meta_customer_only: dict[int, ChargeMeta] = {}
        gb_known_amount = func.coalesce(func.sum(case((LedgerEntry.gb_amount.is_not(None), LedgerEntry.amount), else_=0.0)), 0.0)
        meta_specs = (
            (LedgerEntry.account_id, (LedgerEntry.account_id.is_not(None),), self._meta_by_account),
            (LedgerEntry.group_id, (LedgerEntry.account_id.is_(None), LedgerEntry.group_id.is_not(None)), self._meta_group_only),
            (LedgerEntry.customer_id, (LedgerEntry.account_id.is_(None), LedgerEntry.group_id.is_(None), LedgerEntry.customer_id.is_not(None)), self._meta_customer_only),
        )
        for id_col, conditions, bucket in meta_specs:
            stmt = (
                select(id_col, func.count(LedgerEntry.id), func.count(LedgerEntry.gb_amount), gb_known_amount)
                .where(_live, *conditions, LedgerEntry.type == LedgerType.charge)
                .group_by(id_col)
            )
            if since is not None:
                stmt = stmt.where(LedgerEntry.date >= since)
            for scope_id, n_all, n_gb, amt_gb in session.exec(stmt).all():
                bucket[scope_id] = (int(n_all), int(n_gb), float(amt_gb))

        # How much of each account's current meter epoch its charges have
        # ALREADY attributed as consumed (see attributable_consumed_gb) —
        # accrued usage minus this is the live "in progress" figure
        # gb_pending reports. Entries dated at or before the epoch's start
        # belong to the previous epoch (closure charges are dated exactly at
        # it — every charge site stamps date=now and the same `now` becomes
        # the new usage_baseline_at) and are excluded by the strict compare.
        self._epoch_consumed: dict[int, float] = defaultdict(float)
        accounts_by_id = {a.id: a for a in self._accounts}
        consumed_rows = session.exec(
            select(LedgerEntry.account_id, LedgerEntry.consumed_gb, LedgerEntry.date)
            .where(_live, LedgerEntry.account_id.is_not(None), LedgerEntry.consumed_gb.is_not(None))
        ).all()
        for acc_id, c_gb, entry_date in consumed_rows:
            account = accounts_by_id.get(acc_id)
            if account is None or c_gb is None:
                continue
            epoch_start = account.usage_baseline_at
            if epoch_start is not None and entry_date is not None:
                # Both round-trip through SQLite as naive — normalise anyway
                # so an in-session aware value can't raise on comparison.
                if epoch_start.tzinfo is not None:
                    epoch_start = epoch_start.replace(tzinfo=None)
                if entry_date.tzinfo is not None:
                    entry_date = entry_date.replace(tzinfo=None)
                if entry_date <= epoch_start:
                    continue
            self._epoch_consumed[acc_id] += c_gb

        self._members: dict[int, list[Account]] = defaultdict(list)
        self._owned_directly: dict[int, list[Account]] = defaultdict(list)
        for a in self._accounts:
            if a.group_id is not None:
                self._members[a.group_id].append(a)
            elif a.customer_id is not None:
                # Grouped accounts roll up through their GROUP (which rolls up
                # to its representative), never also through their own
                # customer — that would be the same double count again.
                self._owned_directly[a.customer_id].append(a)

        self._pending_cache: dict[int, float] = {}
        self._pending_gb_cache: dict[int, float] = {}

    # ------------------------------------------------------------- accounts
    def account_posted(self, account: Account) -> float:
        return self._posted_by_account.get(account.id, 0.0)

    def account_credits(self, account: Account) -> Optional[float]:
        """Gross credit (payment) amounts posted against this account in the
        window. None = no credit row in the window at all — displayed as
        "—", never as a lying 0 (same convention as the GB figures)."""
        return self._credits_by_account.get(account.id)

    def account_pending(self, account: Account) -> float:
        """Accrued but not yet invoiced, at this account's effective rate."""
        if account.id not in self._pending_cache:
            group = self._groups.get(account.group_id) if account.group_id else None
            mode = effective_billing_mode(self.session, account, group)
            billable_gb = billable_bytes(account, mode) / GB
            self._pending_gb_cache[account.id] = round(billable_gb, 3)
            self._pending_cache[account.id] = round(billable_gb * effective_rate(self.session, account, group), 2)
        return self._pending_cache[account.id]

    def account_pending_gb(self, account: Account) -> float:
        """The GB sibling of account_pending: what is BILLABLE but not yet
        invoiced — the whole unbilled package for prepay, the metered usage
        for payg. NOT account_gb_pending, which is live usage (a 40 GB package
        with 2.3 GB used is 40 here and 2.3 there); only this one belongs next
        to account_pending's money."""
        self.account_pending(account)
        return self._pending_gb_cache[account.id]

    def account_charge_meta(self, account: Account) -> ChargeMeta:
        return self._meta_by_account.get(account.id, (0, 0, 0.0))

    def account_net(self, account: Account) -> float:
        return round(self.account_posted(account) + self.account_pending(account), 2)

    def account_gb(self, account: Account) -> GbTotals:
        """(gb_charged, gb_consumed, charged_amount, consumed_amount) posted
        against this account — components are None when no charge row in
        scope carries them (see GbTotals)."""
        return self._gb_by_account.get(account.id, (None, None, None, None))

    def account_gb_pending(self, account: Account) -> float:
        """Usage accrued since the account's current meter epoch started that
        no charge has attributed yet — the GB sibling of account_pending
        (live, "right now", deliberately unaffected by `since`)."""
        accrued_gb = max(0, account.used_traffic - account.usage_baseline) / GB
        return round(max(0.0, accrued_gb - self._epoch_consumed.get(account.id, 0.0)), 3)

    # --------------------------------------------------------------- groups
    def group_members(self, group: Group) -> list[Account]:
        return self._members.get(group.id, [])

    def group_posted(self, group: Group) -> float:
        members = sum(self.account_posted(a) for a in self.group_members(group))
        return round(members + self._posted_group_only.get(group.id, 0.0), 2)

    def group_credits(self, group: Group) -> Optional[float]:
        """Gross credits in this group's window: member accounts + group-only
        rows (same roll-up shape as group_posted, None-propagating)."""
        total = self._credits_group_only.get(group.id)
        for a in self.group_members(group):
            total = _merge_opt(total, self._credits_by_account.get(a.id))
        return total

    def group_pending(self, group: Group) -> float:
        return round(sum(self.account_pending(a) for a in self.group_members(group)), 2)

    def group_net(self, group: Group) -> float:
        return round(self.group_posted(group) + self.group_pending(group), 2)

    def group_pending_gb(self, group: Group) -> float:
        return round(sum(self.account_pending_gb(a) for a in self.group_members(group)), 3)

    def group_charge_meta(self, group: Group) -> ChargeMeta:
        meta: ChargeMeta = self._meta_group_only.get(group.id, (0, 0, 0.0))
        for a in self.group_members(group):
            meta = _merge_meta(meta, self.account_charge_meta(a))
        return meta

    def group_gb(self, group: Group) -> GbTotals:
        totals: GbTotals = (None, None, None, None)
        for a in self.group_members(group):
            totals = _merge_gb(totals, self._gb_by_account.get(a.id, (None, None, None, None)))
        totals = _merge_gb(totals, self._gb_group_only.get(group.id, (None, None, None, None)))
        return totals

    def group_gb_pending(self, group: Group) -> float:
        return round(sum(self.account_gb_pending(a) for a in self.group_members(group)), 3)

    # ------------------------------------------------------------ customers
    def customer_accounts(self, customer: Customer) -> list[Account]:
        """Accounts this customer pays for directly (not via a group)."""
        return self._owned_directly.get(customer.id, [])

    def represented_groups(self, customer: Customer) -> list[Group]:
        return [g for g in self._groups.values() if g.representative_customer_id == customer.id]

    def customer_posted(self, customer: Customer) -> float:
        total = sum(self.account_posted(a) for a in self.customer_accounts(customer))
        total += sum(self.group_posted(g) for g in self.represented_groups(customer))
        total += self._posted_customer_only.get(customer.id, 0.0)
        return round(total, 2)

    def customer_credits(self, customer: Customer) -> Optional[float]:
        """Same roll-up shape as customer_posted: directly-owned accounts +
        represented groups + customer-only rows, None-propagating."""
        total: Optional[float] = None
        for a in self.customer_accounts(customer):
            total = _merge_opt(total, self._credits_by_account.get(a.id))
        for g in self.represented_groups(customer):
            total = _merge_opt(total, self.group_credits(g))
        total = _merge_opt(total, self._credits_customer_only.get(customer.id))
        return total

    def customer_pending(self, customer: Customer) -> float:
        total = sum(self.account_pending(a) for a in self.customer_accounts(customer))
        total += sum(self.group_pending(g) for g in self.represented_groups(customer))
        return round(total, 2)

    def customer_net(self, customer: Customer) -> float:
        return round(self.customer_posted(customer) + self.customer_pending(customer), 2)

    def customer_pending_gb(self, customer: Customer) -> float:
        total = sum(self.account_pending_gb(a) for a in self.customer_accounts(customer))
        total += sum(self.group_pending_gb(g) for g in self.represented_groups(customer))
        return round(total, 3)

    def customer_charge_meta(self, customer: Customer) -> ChargeMeta:
        meta: ChargeMeta = self._meta_customer_only.get(customer.id, (0, 0, 0.0))
        for a in self.customer_accounts(customer):
            meta = _merge_meta(meta, self.account_charge_meta(a))
        for g in self.represented_groups(customer):
            meta = _merge_meta(meta, self.group_charge_meta(g))
        return meta

    def customer_gb(self, customer: Customer) -> GbTotals:
        """Same roll-up shape as customer_posted: directly-owned accounts +
        represented groups + customer-only entries — never both paths for a
        grouped account."""
        totals: GbTotals = (None, None, None, None)
        for a in self.customer_accounts(customer):
            totals = _merge_gb(totals, self._gb_by_account.get(a.id, (None, None, None, None)))
        for g in self.represented_groups(customer):
            totals = _merge_gb(totals, self.group_gb(g))
        totals = _merge_gb(totals, self._gb_customer_only.get(customer.id, (None, None, None, None)))
        return totals

    def customer_gb_pending(self, customer: Customer) -> float:
        total = sum(self.account_gb_pending(a) for a in self.customer_accounts(customer))
        total += sum(self.group_gb_pending(g) for g in self.represented_groups(customer))
        return round(total, 3)


def account_posted_balance(session: Session, account_id: int) -> float:
    """One account's posted balance, read directly — for the settle endpoints,
    which need this mid-transaction and shouldn't pay for a whole MoneyBook."""
    from sqlmodel import func
    stmt = select(LedgerEntry.type, func.sum(LedgerEntry.amount)).where(LedgerEntry.voided_at.is_(None), LedgerEntry.account_id == account_id).group_by(LedgerEntry.type)
    return sum(amount if l_type == LedgerType.charge else -amount for l_type, amount in session.exec(stmt).all())


def group_only_posted_balance(session: Session, group_id: int) -> float:
    """The part of a group's posted balance that belongs to the group itself
    rather than to any one member (a setup fee, an adjustment). Settling a
    group and marking it paid has to clear this too, or "paid in full" would
    leave the group still owing money it had no member to attribute it to."""
    from sqlmodel import func
    stmt = select(LedgerEntry.type, func.sum(LedgerEntry.amount)).where(LedgerEntry.voided_at.is_(None), LedgerEntry.group_id == group_id, LedgerEntry.account_id.is_(None)).group_by(LedgerEntry.type)
    return sum(amount if l_type == LedgerType.charge else -amount for l_type, amount in session.exec(stmt).all())


GB = 1024**3


def bytes_from_gb(gb: float) -> int:
    return round(gb * GB)


def billable_bytes(account: Account, mode: BillingMode) -> int:
    """payg bills what was actually USED since the last settle (metered:
    used_traffic - usage_baseline). prepay bills the PACKAGE SIZE itself
    since the last settle (data_limit - billed_data_limit) — "prepay" means
    paying for what was sold up front, not for what's been consumed out of
    it; a customer who bought a 42GB package owes for 42GB the moment it's
    sold, not only for whatever fraction of it they've used so far. An
    unlimited (data_limit=None) prepay package has no fixed size to bill
    automatically — invoice it manually instead."""
    if mode == BillingMode.payg:
        return max(0, account.used_traffic - account.usage_baseline)
    if not account.data_limit:  # None or Marzban's 0 == unlimited
        import logging
        logging.getLogger(__name__).warning("Prepay unlimited account %s (id=%s) requires manual invoicing. Returning 0.", account.marzban_username, account.id)
        return 0
    return max(0, account.data_limit - account.billed_data_limit)


def sync_marzban_fields(account: Account, marzban_user: dict) -> None:
    """Mirrors a Marzban API response (reset/modify/create) onto the local
    Account row — the 6 fields any such call can change. Shared by
    reset_account and every payg settle path (settle_account/settle_group/
    settle_group_member) so this stays in one place instead of drifting
    across copies.

    subscription_url is mirrored with `or`, never a plain assignment: the
    token in it exists only in Marzban and cannot be recomputed here, so a
    response that simply omits the field must leave the stored value alone
    rather than blanking the one copy this dashboard has."""
    account.used_traffic = marzban_user.get("used_traffic", 0)
    account.lifetime_used_traffic = marzban_user.get("lifetime_used_traffic", account.lifetime_used_traffic)
    account.expire = marzban_user.get("expire", account.expire)
    account.data_limit = marzban_user.get("data_limit", account.data_limit)
    account.status = marzban_user.get("status", account.status)
    account.subscription_url = marzban_user.get("subscription_url") or account.subscription_url


def roll_payg_baseline_after_reset(account: Account, now: datetime) -> None:
    """After Marzban usage has actually been reset (used_traffic is now the
    post-reset value — normally 0), the payg billing baseline must roll to
    match, or the next settle would either bill the same usage twice, or —
    if the post-reset value landed below the old baseline — silently bill
    nothing until usage climbs back past it. Call this AFTER
    sync_marzban_fields, never before (it reads the just-synced
    used_traffic)."""
    account.usage_baseline = account.used_traffic
    account.usage_baseline_at = now


def neutralize_billed_baseline(session: Session, account: Account, reason: str, created_by: Optional[str] = None) -> bool:
    """Point billed_data_limit at the CURRENT data_limit — the exact one line
    every prepay settle has always written (`billed_data_limit = data_limit
    or 0`; settle_account, reset_account, settle_group and settle_group_member
    all carry it) — extracted so the effective-mode-flip guards
    (update_relationship into a prepay group, update_group flipping
    payg→prepay) reuse the real pattern instead of growing a divergent copy.

    Why this has to exist: while an account bills as payg, prepay's formula
    (data_limit - billed_data_limit) is never evaluated, so billed_data_limit
    silently goes stale there (the payg standard-shape sweep to the 300GB
    Marzban cap left old prepay leftovers sitting on swept accounts). The
    moment such an account's EFFECTIVE mode flips payg→prepay — joining a
    prepay group, or its group flipping — that stale leftover is suddenly
    read as hundreds of GB of a "sold but uninvoiced package", i.e. phantom
    debt the customer never bought (live case: Mahan, 2026-09-28, owes-now
    jumped ~154k → ~1,425k in one group assignment). Neutralizing at the flip
    keeps the baseline honest: a REAL package sale still bills normally via
    adjust+bill_added_gb or the next settle.

    billed_data_limit itself is only dangerous in the payg→prepay direction
    (prepay→payg leaves it inert — payg's billable_bytes never reads it).
    2026-10-20: that's a separate field from usage_baseline, which IS live
    the moment a flip lands on payg, and was NOT being neutralized anywhere —
    see roll_usage_baseline_on_payg_entry below for that half of the guard.

    NOT money: writes no LedgerEntry and touches nothing else — just this
    one internal baseline field that only the prepay branch reads, plus an
    AccountEvent audit row WHEN (and only when) the value actually changed.
    Returns True when it wrote something, False when there was nothing to
    neutralize (callers must not treat False as an error — it's the common
    case for accounts whose baseline was already current)."""
    target = account.data_limit or 0
    if account.billed_data_limit == target:
        return False
    old_value = account.billed_data_limit
    account.billed_data_limit = target
    session.add(AccountEvent(
        account_id=account.id,
        action="billed_baseline_neutralized",
        detail=(
            f"billed_data_limit {old_value} -> {target} bytes "
            f"({old_value / GB:.3f} -> {target / GB:.3f} GB): {reason}"
        ),
        created_by=created_by,
    ))
    return True


def roll_usage_baseline_on_payg_entry(session: Session, account: Account, reason: str, created_by: Optional[str] = None) -> bool:
    """Snap usage_baseline to the account's CURRENT used_traffic the moment
    its effective billing mode flips TO payg — the prepay->payg counterpart
    of neutralize_billed_baseline above.

    2026-10-20: confirmed this guard never existed. usage_baseline defaults
    to 0 and, per its own docstring in models.py, is NEVER touched while an
    account bills as prepay (deliberately: conflating it with
    billed_data_limit would let an unrelated usage event corrupt package
    billing). So a prepay account mid-package with, say, 40 GB of its own
    40GB-of-60GB PAID-FOR package already consumed flips to payg with
    usage_baseline still 0 — billable_bytes(payg) = used_traffic -
    usage_baseline immediately reads 40 GB of brand-new "pending" debt for
    usage the customer already paid for under the prepay package, which the
    very next settle (manual or payg_monthly_job's automatic one) posts as a
    real charge. Three call sites flip an account's effective mode to payg:
    update_billing's own billing_mode field, update_relationship's group_id
    re-pointing, and update_group's group-wide flip -- all three need this.

    NOT money by itself: writes no LedgerEntry and touches nothing else —
    just this one internal baseline field, plus an audit row when (and only
    when) the value actually changed. Returns True when it wrote something."""
    if account.usage_baseline == account.used_traffic:
        return False
    old_value = account.usage_baseline
    account.usage_baseline = account.used_traffic
    account.usage_baseline_at = utcnow()
    session.add(AccountEvent(
        account_id=account.id,
        action="usage_baseline_rolled_on_payg_entry",
        detail=(
            f"usage_baseline {old_value} -> {account.usage_baseline} bytes "
            f"({old_value / GB:.3f} -> {account.usage_baseline / GB:.3f} GB): {reason}"
        ),
        created_by=created_by,
    ))
    return True


def is_pristine_account(session: Session, account: Account) -> bool:
    """True for an account that was created and never actually SOLD or USED:
    zero traffic ever observed, nothing billed on it, no live ledger row
    against it.

    2026-11-30 (owner: niroo_shayan, created then flipped to payg 15 s later,
    came out owing 1,500,000): creating an account in the dashboard gives it
    a default package size with billed_data_limit = 0, so "data_limit -
    billed_data_limit" reads as a whole sold-but-uninvoiced package. That is
    only true once someone actually sold it (a bill/settle/adjust with
    billing) or the customer started using it. An untouched account switched
    to payg is simply a payg account from the start — charging it the default
    package is a phantom debt, the mirror image of the 2026-11-26 bug where a
    REAL package vanished at the flip. Any usage or any ledger row on the
    account keeps the 11-26 close-out behaviour."""
    if (account.billed_data_limit or 0) > 0:
        return False
    if (account.used_traffic or 0) > 0 or (account.usage_baseline or 0) > 0:
        return False
    if (account.lifetime_used_traffic or 0) > (account.first_seen_traffic or 0):
        return False
    live_rows = session.exec(
        select(LedgerEntry.id).where(
            LedgerEntry.account_id == account.id,
            LedgerEntry.voided_at.is_(None),
        ).limit(1)
    ).first()
    return live_rows is None


def snapshot_prepay_package_due(session: Session, account: Account) -> Optional[dict]:
    """What this account owes for its CURRENT prepay package right now — the
    sold-but-uninvoiced part (data_limit - billed_data_limit) at today's
    effective rate — or None when nothing is owed.

    2026-11-26 (owner: «هر اکانتی رو از prepay میکنم payg بدهیش صفر میشه»,
    live: group ghandehari, agha_reza_new): prepay's pending IS the package,
    and payg's pending is used_traffic - usage_baseline. Flipping prepay->payg
    rolled usage_baseline to used_traffic (roll_usage_baseline_on_payg_entry)
    and left the package un-invoiced, so the account's pending silently
    collapsed from "the package" to 0 — real money the customer owed vanished
    from every balance, with no ledger row to show it ever existed. Closing a
    package out at the flip is exactly what a plan-end/manual settle does
    (charge the whole package, billed_data_limit = data_limit), so the flip
    does the same.

    MUST be called BEFORE anything mutates the account (billing_mode,
    group_id, data_limit via the payg shape, the group's rate): the package
    size and the rate are read from the prepay world being left."""
    if not account.data_limit:  # unlimited prepay: no fixed package, invoice by hand
        return None
    if is_pristine_account(session, account):
        return None
    due_bytes = max(0, account.data_limit - (account.billed_data_limit or 0))
    if due_bytes <= 0:
        return None
    due_gb = due_bytes / GB
    rate = effective_rate(session, account)
    amount = round(due_gb * rate, 2)
    if amount <= 0:
        return None
    return {
        "gb": round(due_gb, 3),
        "rate": rate,
        "amount": amount,
        "consumed_gb": attributable_consumed_gb(session, account),
        "new_billed": account.data_limit,
    }


def bill_prepay_package_on_payg_entry(
    session: Session, account: Account, due: Optional[dict], reason: str, created_by: Optional[str] = None,
) -> Optional[LedgerEntry]:
    """Posts the charge snapshot_prepay_package_due measured, in the same
    transaction as the mode flip, and marks the package billed. Returns the
    entry (None when nothing was owed or the account has no customer to owe it
    — a charge with no customer never shows in any balance; that case is
    logged on the account instead of lost silently)."""
    if not due:
        return None
    if not account.customer_id:
        session.add(AccountEvent(
            account_id=account.id,
            action="prepay_package_not_billed_on_payg_entry",
            detail=f"{due['gb']:g} GB ({due['amount']:g}) of package left un-invoiced: account has no customer ({reason})",
            created_by=created_by,
        ))
        return None
    entry = LedgerEntry(
        type=LedgerType.charge,
        amount=due["amount"],
        customer_id=account.customer_id,
        group_id=account.group_id,
        account_id=account.id,
        note=f"Package settlement at switch to pay-as-you-go ({utcnow().date().isoformat()})",
        source=LedgerSource.web,
        gb_amount=due["gb"],
        consumed_gb=due["consumed_gb"],
        consumed_amount=round(due["consumed_gb"] * due["rate"], 2),
        created_by=created_by,
    )
    session.add(entry)
    account.billed_data_limit = due["new_billed"]
    session.add(AccountEvent(
        account_id=account.id,
        action="prepay_package_billed_on_payg_entry",
        detail=f"charged {due['amount']:g} for {due['gb']:g} GB package at rate {due['rate']:g}: {reason}",
        created_by=created_by,
    ))
    return entry


def get_settings(session: Session) -> AppSettings:
    settings = session.get(AppSettings, 1)
    if settings is None:
        settings = AppSettings(id=1)
        session.add(settings)
        session.commit()
        session.refresh(settings)
    return settings


def get_default_rate(session: Session) -> float:
    return get_settings(session).default_rate_per_gb or 0


billing_lock = asyncio.Lock()


def serialise_billing(fn):
    """Runs the decorated endpoint one at a time, across the whole process.

    The settle/reset paths were written as SELECT ... with_for_update(), which
    is a silent no-op on SQLite: it parses, locks nothing, and reads exactly
    like protection that is not there. Two settles for the same account
    arriving together would each compute the amount from the same baseline
    and post two charges. This makes that impossible while the backend is one
    process — which the deployment is, and which the docstring above
    with_for_update's remaining uses says out loud.

    CONSTRAINT (found live by the 2026-09-27 delegate concurrency test): the
    wrapper is defined HERE, so FastAPI resolves the decorated endpoint's
    annotations against THIS module's globals. A router module using
    `from __future__ import annotations` therefore breaks the moment it uses
    this decorator — its string annotations (`body: SomeSchema`) resolve
    against services.py's namespace, fail, and the request body silently
    becomes a phantom 422 "query" parameter. Keep the routers that use this
    decorator free of the postponed-annotations import (see
    routers/delegate.py's module note).
    """
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        async with billing_lock:
            return await fn(*args, **kwargs)
    return wrapper


class IdempotencyConflict(Exception):
    """The same Idempotency-Key came back with a DIFFERENT request body.
    The router turns this into HTTP 409 — answering the new request with the
    old result would tell the caller their (different) write happened when
    it did not."""


class IdempotencyRegistry:
    """Optional client-supplied idempotency for money-mutating POST endpoints
    (header `Idempotency-Key`): a double-click, a second tab or an automatic
    retry carrying the SAME key and the SAME body returns the first request's
    result instead of performing the mutation a second time. The ledger is
    append-only and an adjust re-runs a Marzban modify, so a duplicated write
    on either endpoint silently invents money or re-applies a change.

    In-memory on purpose: the backend is one process (see serialise_billing
    above), a restart only forgets keys that are minutes old, and no schema
    change is needed. Requests WITHOUT the header behave exactly as before —
    a legitimately repeated identical entry is never blocked.

    F13 (2026-10-23): this class is the ONE implementation, extracted from
    routers/ledger.py so POST /api/accounts/{id}/adjust could get the same
    guarantee without copy-pasting divergent logic (§4.8). The
    fingerprint/compare/replay/TTL rules live only here.

    Two entry points, because the two endpoints run on different executors
    and the lock type follows the executor:

      * run_sync   — sync endpoints (they run in FastAPI's thread pool, so
                     threads genuinely race): pass a threading.Lock.
      * run_async  — async endpoints (they share one event loop, where a
                     threading.Lock held across an await would deadlock
                     against itself): pass an asyncio.Lock.

    `run` performs the write and returns `(result, stored_id)`; `fetch`
    re-reads a previous result in the CURRENT request's session — ORM objects
    must never be stored or shared across sessions, so only the id is kept."""

    _TTL_ENTRIES = 2000

    def __init__(self, *, lock):
        self._lock = lock
        # key -> (stored id, request fingerprint)
        self._seen: dict[str, tuple[int, str]] = {}

    def _check_locked(self, key: str, fingerprint: str, fetch):
        """Returns the stored result to replay, or None to proceed. Caller
        holds the lock across check + write + commit so two concurrent
        requests with one key can't both pass the check."""
        seen = self._seen.get(key)
        if seen is None:
            return None
        stored_id, seen_fp = seen
        if seen_fp != fingerprint:
            raise IdempotencyConflict()
        return fetch(stored_id)

    def _remember_locked(self, key: str, stored_id: int, fingerprint: str) -> None:
        self._seen[key] = (stored_id, fingerprint)
        while len(self._seen) > self._TTL_ENTRIES:
            self._seen.pop(next(iter(self._seen)))

    def run_sync(self, key: Optional[str], fingerprint: str, *, run, fetch):
        if not key:
            result, _stored = run()
            return result
        with self._lock:
            replay = self._check_locked(key, fingerprint, fetch)
            if replay is not None:
                return replay
            result, stored_id = run()
            self._remember_locked(key, stored_id, fingerprint)
            return result

    async def run_async(self, key: Optional[str], fingerprint: str, *, run, fetch):
        if not key:
            result, _stored = await run()
            return result
        async with self._lock:
            replay = self._check_locked(key, fingerprint, fetch)
            if replay is not None:
                return replay
            result, stored_id = await run()
            self._remember_locked(key, stored_id, fingerprint)
            return result


def effective_rate(session: Session, account: Account, group: Optional[Group] = None) -> float:
    """account's own rate wins, then its group's rate, then the dashboard-wide
    default — the same fallback chain used everywhere billing math touches a
    rate, so "set a global rate" (the operator's request) actually reaches
    every calculation instead of only the ones someone remembered to update."""
    if account.rate_per_gb is not None:
        return account.rate_per_gb
    if group is None and account.group_id is not None:
        group = session.get(Group, account.group_id)
    if group is not None and group.rate_per_gb is not None:
        return group.rate_per_gb
    return get_default_rate(session)


def effective_billing_mode(session: Session, account: Account, group: Optional[Group] = None) -> BillingMode:
    """A grouped account's OWN billing_mode field is close to vestigial: group
    settle/reset-cycle already bills every member by the GROUP's mode
    regardless of it (see routers/groups.py's _invoice_lines, which never
    checks a member's billing_mode). But the field defaults to 'prepay' and
    nothing ever syncs it to match the group when an account is assigned — so
    a member of a payg group whose own field was simply never touched still
    reads as 'prepay' everywhere that checks the raw field instead of the
    group, contradicting how it's actually billed. The group's mode always
    wins for a grouped account; the account's own field only matters once
    it's standalone."""
    if account.group_id is not None:
        if group is None:
            group = session.get(Group, account.group_id)
        if group is not None:
            return group.billing_mode
    return account.billing_mode


def attributable_consumed_gb(session: Session, account: Account) -> float:
    """The slice of this account's accrued usage (used_traffic - usage_baseline)
    that NO earlier charge has already attributed, in GB — the consumed_gb a
    charge posted RIGHT NOW should carry.

    Charges within one meter epoch (the span since usage_baseline was last
    set — an activation, a payg settle/reset, or a detected external reset)
    split the epoch's consumption between them without overlap: the first
    charge in the epoch attributes everything accrued so far, the next one
    only what accrued since. That's what makes the operator's "40 GB charged,
    33 GB consumed" come out right when two packages are billed once each at
    the end of their life — and keeps it right when one package is billed
    piecemeal (settle, then a top-up, then settling the top-up).

    Only meaningful for prepay-mode charge sites: payg's baseline rolls
    forward at every settle, so its accrued figure IS the cycle's whole
    consumption (sites there pass billable_gb directly). Call BEFORE any
    code path overwrites used_traffic/usage_baseline (sync_marzban_fields,
    activation resets) — those callers document that ordering locally."""
    from sqlmodel import func

    accrued_gb = max(0, account.used_traffic - account.usage_baseline) / GB
    stmt = (
        select(func.sum(LedgerEntry.consumed_gb))
        .where(
            LedgerEntry.voided_at.is_(None),
            LedgerEntry.account_id == account.id,
            LedgerEntry.consumed_gb.is_not(None),
        )
    )
    epoch_start = account.usage_baseline_at
    if epoch_start is not None:
        if epoch_start.tzinfo is not None:
            epoch_start = epoch_start.replace(tzinfo=None)
        # Strictly after: an entry dated exactly at the epoch start is that
        # epoch's own CLOSURE charge (every charge site stamps date=now and
        # the same `now` becomes the new usage_baseline_at), not a member of
        # this one.
        stmt = stmt.where(LedgerEntry.date > epoch_start)
    # Single-aggregate select: .one() yields the scalar directly (same shape
    # as ledger.py's func.max/func.count reads). SUM over an all-NULL or
    # empty set is None — meaning "nothing attributed yet", i.e. zero.
    recorded_total = session.exec(stmt).one() or 0.0
    return round(max(0.0, accrued_gb - recorded_total), 3)


def close_out_payg_usage_before_delete(
    session: Session, account: Account, *, source: LedgerSource, note: str,
    created_by: Optional[str] = None,
) -> Optional[LedgerEntry]:
    """Before permanently removing an account, any UNBILLED payg usage since
    the last settle is a real meter reading that only exists locally —
    deleting the Marzban user without billing it first loses it forever
    (unlike prepay, where the package size is already fixed data, not a
    live reading). Returns the entry to add (caller decides when to
    session.add it — see the "Marzban call before any DB write" ordering
    every deletion here follows), or None if there's nothing owed (prepay,
    or zero accrued usage).

    Also rolls usage_baseline forward when it posts a charge — skipping
    that would leave MoneyBook.account_pending reading the SAME
    already-billed usage as still pending forever, since nothing else ever
    revisits a deleted account's baseline (it's excluded from every
    "operator can still act on this" screen but MoneyBook itself
    deliberately keeps summing deleted accounts' money — see
    Account.deleted_at's own docstring)."""
    mode = effective_billing_mode(session, account)
    if mode != BillingMode.payg:
        return None
    billable_gb = billable_bytes(account, mode) / GB
    rate = effective_rate(session, account)
    amount = round(billable_gb * rate, 2)
    if amount <= 0:
        return None
    entry = LedgerEntry(
        type=LedgerType.charge,
        amount=amount,
        customer_id=account.customer_id,
        group_id=account.group_id,
        account_id=account.id,
        note=note,
        source=source,
        # Payg close-out: the bill IS the meter's final reading — both GB
        # figures are the same here, and the baseline roll below starts a
        # fresh epoch so nothing double-counts later.
        gb_amount=round(billable_gb, 3),
        consumed_gb=round(billable_gb, 3),
        consumed_amount=amount,
        created_by=created_by,
    )
    account.usage_baseline = account.used_traffic
    account.usage_baseline_at = utcnow()
    return entry


def cancel_pending_queued_plan(session: Session, account_id: int) -> None:
    """A pending QueuedPlan (auto-queued by sync_job, or set by hand) left
    behind after an account is deleted would sit 'pending' forever —
    sync_job only ever activates one while iterating Marzban's live user
    list, and a deleted account has left that list for good — so it would
    keep showing as a phantom future charge on
    /api/reports/upcoming-renewals for an account that no longer exists."""
    pending_plan = session.exec(
        select(QueuedPlan).where(QueuedPlan.account_id == account_id, QueuedPlan.status == QueuedPlanStatus.pending)
    ).first()
    if pending_plan is not None:
        pending_plan.status = QueuedPlanStatus.cancelled
        session.add(pending_plan)


def rate_is_configured(session: Session, account: Account, group: Optional[Group] = None) -> bool:
    """Whether something in the chain was actually SET, as opposed to what it
    resolves TO. effective_rate() alone can't distinguish "nobody has ever set
    a rate anywhere" from "an operator explicitly priced this account at 0 for
    a comp/free account" — both resolve to 0, but only the first one should be
    flagged as a misconfiguration."""
    if account.rate_per_gb is not None:
        return True
    if group is None and account.group_id is not None:
        group = session.get(Group, account.group_id)
    if group is not None and group.rate_per_gb is not None:
        return True
    return get_settings(session).default_rate_per_gb is not None


# Below this many days of *observed* usage, a "monthly average" would be
# extrapolated from too little data to be trustworthy (a 6-hour-old observation
# window with 2GB used does NOT mean "144GB/month") — report insufficient_data
# instead of a number.
MIN_USAGE_SAMPLE_DAYS = 3.0
# Below this much time on the CURRENT cycle, a per-cycle pace is noise (an
# hour of downloading would extrapolate to absurd monthly figures) — the
# estimator falls back to the lifetime average until the cycle is this old.
MIN_CYCLE_PACE_DAYS = 0.5
# Below a full billing month of observed history, still show a number (it's
# useful) but flag it as preliminary so the UI can visually distinguish it from
# a settled figure.
FULL_CONFIDENCE_DAYS = 30.0
# The standard shape for a pay-as-you-go account (applied by update_billing
# when an account switches to payg): no expiry to ever "end the plan", and a
# soft cap big enough that the cap-hit billing rhythm stays occasional rather
# than constant — the cap-hit flow bills accrued usage and keeps the account
# alive, which IS payg's normal cycle.
PAYG_DEFAULT_DATA_LIMIT_GB = 300.0


def monthly_avg_usage(account: Account, now: datetime) -> tuple[Optional[float], str, float]:
    """Estimated monthly usage rate for this account — what the auto-queue
    sizes the next plan from, and the "Monthly average" figure the dashboard
    shows (one number, one source of truth, so they can never drift).

    Prefers the CURRENT cycle's observed pace — (used_traffic −
    usage_baseline) over the time since usage_baseline_at — once that cycle
    has MIN_CYCLE_PACE_DAYS of observation. The lifetime average this used
    to be is still the fallback, but it alone had a real blind spot: a user
    who sits idle for weeks and then starts burning 2GB a day keeps showing
    their idle-era average (2.7 GB/mo) while actually running at ~60 GB/mo,
    so auto-queue sizes their next plan at a fraction of their real demand
    and they churn through plans. Usage is what the account is doing NOW.

    Falls back to the lifetime average (observed since first_seen_traffic_at
    — see Account.first_seen_traffic) when: the cycle is unobserved
    (usage_baseline_at missing on legacy rows), younger than
    MIN_CYCLE_PACE_DAYS (a half-day extrapolation is noise), or the user
    hasn't used anything this cycle yet (a zero pace would read as "dead"
    rather than "idle" — the lifetime figure is the honest statement then).

    Returns (monthly_avg_usage_gb, usage_confidence, observed_days) where
    observed_days is the window the returned figure was computed over.
    monthly_avg_usage_gb is None below MIN_USAGE_SAMPLE_DAYS of observed
    history — too little data for a trustworthy monthly rate, not a number
    to guess. `now` must be naive (see callers: this compares directly
    against usage_baseline_at/first_seen_traffic_at/created_at, which
    round-trip through SQLite as naive)."""
    # Current-cycle pace: what the account is actually doing now.
    if account.usage_baseline_at is not None:
        cycle_days = (now - account.usage_baseline_at).total_seconds() / 86400
        cycle_bytes = max(0, account.used_traffic - account.usage_baseline)
        if cycle_days >= MIN_CYCLE_PACE_DAYS and cycle_bytes > 0:
            cycle_avg_gb = round((cycle_bytes / GB) / cycle_days * 30, 2)
            usage_confidence = "full" if cycle_days >= FULL_CONFIDENCE_DAYS else "preliminary"
            return cycle_avg_gb, usage_confidence, cycle_days

    # Lifetime fallback: the whole observed history since first sight.
    observed_since = account.first_seen_traffic_at or account.created_at
    observed_days = (now - observed_since).total_seconds() / 86400
    # max(0, ...): never negative, even if Marzban's lifetime counter were
    # ever reset below the captured baseline (it's meant to be monotonic,
    # but this keeps a platform anomaly from producing a negative rate).
    observed_bytes = max(0, account.lifetime_used_traffic - account.first_seen_traffic)

    if observed_days < MIN_USAGE_SAMPLE_DAYS:
        return None, "insufficient_data", observed_days
    monthly_avg_usage_gb = round((observed_bytes / GB) / observed_days * 30, 2)
    usage_confidence = "full" if observed_days >= FULL_CONFIDENCE_DAYS else "preliminary"
    return monthly_avg_usage_gb, usage_confidence, observed_days


def enrich_accounts(session: Session, accounts: list[Account], book: Optional[MoneyBook] = None,
                    since_book: Optional[MoneyBook] = None) -> list:
    """Builds the AccountRow shape (balance, effective rate, monthly-average
    usage, etc.) shared by every endpoint that lists accounts — accounts.py's
    own list/detail routes, and customers.py/groups.py's account sub-lists —
    so all of them agree on the same resolved numbers instead of each screen
    computing (or failing to compute) its own version.

    Pass an existing `book` when the caller already built one (a group page
    also needs the group's own totals), so the rows and the header total come
    from the same snapshot.

    `since_book` (a MoneyBook built with since=…) fills the row's window
    fields (`payer_balance_since`/`net_owed_since`) for the list pages'
    date-picker; omitted (the default) leaves them None — the exact previous
    shape for every existing caller."""
    from app.schemas import AccountRead, AccountRow  # local import: schemas imports nothing from here, avoids a cycle

    book = book or MoneyBook(session)
    customer_ids = {a.customer_id for a in accounts if a.customer_id}
    group_ids = {a.group_id for a in accounts if a.group_id}
    account_ids = {a.id for a in accounts if a.id is not None}
    
    customers = {c.id: c for c in session.exec(select(Customer).where(Customer.id.in_(customer_ids))).all()} if customer_ids else {}
    groups = {g.id: g for g in session.exec(select(Group).where(Group.id.in_(group_ids))).all()} if group_ids else {}
    # Batch-load pending QueuedPlans for all accounts at once (avoids N+1).
    accounts_with_next_plan: set[int] = set()
    if account_ids:
        pending_plans = session.exec(
            select(QueuedPlan.account_id).where(
                QueuedPlan.account_id.in_(account_ids),
                QueuedPlan.status == QueuedPlanStatus.pending,
            )
        ).all()
        accounts_with_next_plan = set(pending_plans)

    # Creation origin per account (owner ask 2026-10-24: «کدوم خودم زدم کدوم
    # باته») — batch-loaded once, never per-row. Two sources, joined in this
    # order: a ShopOrder delivered onto the account is AUTHORITATIVE (the shop
    # bot minted it, whatever the audit event says), then the account's newest
    # creation-shaped AccountEvent (panel create / bulk batch / delegate
    # self-service). An account with NEITHER was adopted from Marzban by the
    # sync job (the only remaining writer of Account rows) — or predates the
    # events table entirely; both read as "not minted by this dashboard".
    origin_by_account: dict[int, tuple[Optional[str], Optional[str]]] = {}
    if account_ids:
        shop_order_rows = session.exec(
            select(ShopOrder.account_id, ShopOrder.id).where(ShopOrder.account_id.in_(account_ids))
        ).all()
        shop_order_by_account = {acc_id: order_id for acc_id, order_id in shop_order_rows}
        origin_events: dict[int, AccountEvent] = {}
        for ev in session.exec(
            select(AccountEvent).where(
                AccountEvent.account_id.in_(account_ids),
                AccountEvent.action.in_(["create", "delegate_create"]),
            )
        ).all():
            # Rows come unordered-ish; iterating in date order is not needed —
            # keep the LAST one per account by primary key (creation events are
            # once-per-life; a duplicate means a restore/migration landed twice,
            # and the newest row is the one that stuck).
            if ev.account_id not in origin_events or (ev.id or 0) > (origin_events[ev.account_id].id or 0):
                origin_events[ev.account_id] = ev
        for a in accounts:
            if a.id is None:
                continue
            order_id = shop_order_by_account.get(a.id)
            if order_id is not None:
                origin_by_account[a.id] = ("shop", f"order #{order_id}")
                continue
            ev = origin_events.get(a.id)
            if ev is None:
                origin_by_account[a.id] = ("sync", None)
            elif ev.action == "delegate_create":
                origin_by_account[a.id] = ("delegate", ev.detail)
            elif (ev.detail or "").startswith("Created via bulk batch"):
                origin_by_account[a.id] = ("bulk", ev.created_by)
            else:
                origin_by_account[a.id] = ("web", ev.created_by)

    # created_at/first_seen_traffic_at round-trip through SQLite as naive even
    # though utcnow() produces an aware datetime (same quirk documented in
    # reports.py) — strip tzinfo here too so the subtraction below doesn't raise.
    now = utcnow().replace(tzinfo=None)
    rows = []
    for a in accounts:
        monthly_avg_usage_gb, usage_confidence, observed_days = monthly_avg_usage(a, now)

        customer = customers.get(a.customer_id) if a.customer_id else None
        group = groups.get(a.group_id) if a.group_id else None

        eff_mode = effective_billing_mode(session, a, group)
        # All three come from the one MoneyBook snapshot — see its docstring
        # for why posted/pending/net are defined the way they are, and why
        # every screen must read them from here rather than re-deriving.
        pending = book.account_pending(a)
        balance = round(book.account_posted(a), 2)

        rows.append(
            AccountRow(
                **AccountRead.model_validate(a, from_attributes=True).model_dump(),
                customer_name=customer.name if customer else None,
                group_name=group.name if group else None,
                effective_rate=effective_rate(session, a, group),
                rate_configured=rate_is_configured(session, a, group),
                payer_balance=balance,
                pending_amount=pending,
                # Posted debt and unbilled usage are the same debt at two
                # stages, not two separate debts — a payment already made
                # must count against usage not yet invoiced.
                net_owed=round(balance + pending, 2),
                effective_billing_mode=eff_mode,
                monthly_avg_usage_gb=monthly_avg_usage_gb,
                usage_confidence=usage_confidence,
                usage_sample_days=round(observed_days, 1),
                has_next_plan=a.id in accounts_with_next_plan,
                payer_balance_since=round(since_book.account_posted(a), 2) if since_book else None,
                net_owed_since=(round(since_book.account_posted(a) + pending, 2) if since_book else None),
                created_via=origin_by_account.get(a.id, (None, None))[0],
                created_via_detail=origin_by_account.get(a.id, (None, None))[1],
            )
        )
    return rows
