from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, model_validator

from app.models import (
    AccountRole,
    BillingMode,
    LedgerSource,
    LedgerType,
    ShopOrderStatus,
    ShopTopupStatus,
    ShopWalletEntryType,
)
from app.bulk_accounts import MAX_BULK_COUNT, MAX_NAME_INDEX

# ---- Customer ----------------------------------------------------------


class CustomerCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100, pattern=r".*\S.*")
    contact: Optional[str] = None
    is_group_rep: bool = False
    kind: str = Field(default="individual", pattern=r"^(individual|family)$")


class CustomerUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=100, pattern=r"\S")
    contact: Optional[str] = Field(default=None, max_length=120)
    is_group_rep: Optional[bool] = None
    kind: Optional[str] = Field(default=None, pattern=r"^(individual|family)$")


class CustomerRead(BaseModel):
    id: int
    name: str
    contact: Optional[str]
    is_group_rep: bool
    kind: str = "individual"
    created_at: datetime
    archived_at: Optional[datetime] = None


class CustomerWithBalance(CustomerRead):
    # Roll-up of the accounts they own plus the groups they represent (see
    # services.MoneyBook). POSTED only; prefer net_owed for display.
    balance: float
    # balance + everything not yet invoiced across those same accounts and
    # groups — what this customer owes right now.
    net_owed: float  # positive = customer owes us (بدهی), negative = we owe them (طلب)
    account_count: int
    # Names of groups this customer is the billing representative for —
    # computed from Group rows (never from the manual is_group_rep flag, which
    # can drift), so the customer list can show real representation without a
    # client-side join against the full group list.
    represented_group_names: list[str] = []
    # Present ONLY when the list endpoint was called with ?since= (the list
    # pages' date-picker): the POSTED balance restricted to the window — the
    # same MoneyBook(since=…) math as GET /api/ledger/balance — and net_owed
    # over the window, which is posted_since + CURRENT pending (pending is a
    # live figure and window-blind by nature, same as the Balance-since
    # widget; D13-BS). None = no window requested; every existing caller is
    # unaffected.
    balance_since: Optional[float] = None
    net_owed_since: Optional[float] = None


# ---- Group ---------------------------------------------------------------


class GroupCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100, pattern=r"\S")
    representative_customer_id: int
    billing_cycle_days: int = Field(default=30, ge=1, le=365)
    rate_per_gb: Optional[float] = Field(default=None, ge=0.0)
    billing_mode: BillingMode = BillingMode.payg


class GroupUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=100, pattern=r"\S")
    billing_cycle_days: Optional[int] = Field(default=None, ge=1, le=365)
    rate_per_gb: Optional[float] = Field(default=None, ge=0.0)
    billing_mode: Optional[BillingMode] = None


class GroupSettleRequest(BaseModel):
    """Settling posts a CHARGE — the debt becomes formal/real, not a record
    that payment was received. mark_paid additionally posts a matching
    credit in the same call, netting the balance back to 0 (settled) — for
    the common "they paid me right now" case.

    pay_scope only matters when mark_paid=True: "full" (default) credits
    whatever's owed AFTER this cycle's charge lands (old debt + new charge).
    "prior_only" credits just the balance that existed BEFORE this charge —
    for a customer who's paying off an old cycle right now but hasn't paid
    this new one yet, so today's payment doesn't get silently applied to a
    charge they haven't actually paid for."""

    mark_paid: bool = False
    pay_scope: Literal["full", "prior_only"] = "full"


class InvoiceLine(BaseModel):
    account_id: int
    marzban_username: str
    billable_gb: float
    rate_per_gb: float
    amount: float


class GroupRead(BaseModel):
    id: int
    name: str
    representative_customer_id: int
    billing_cycle_days: int
    rate_per_gb: Optional[float]
    billing_mode: BillingMode
    last_settled_at: Optional[datetime]
    created_at: datetime


class GroupWithBalance(GroupRead):
    # Roll-up of this group's members plus any group-level entry not tied to
    # one member — see services.MoneyBook. POSTED only; prefer net_owed.
    balance: float
    # balance + pending_amount: what the group owes right now, and exactly the
    # sum of the members' own net_owed. Guaranteed to reconcile with the rows
    # shown underneath it because it is literally computed as their sum.
    net_owed: float
    account_count: int
    # Marzban's own used_traffic counter, summed — NOT what should drive
    # billing (see current_cycle_used_bytes for that): Marzban can reset this
    # independently of when WE last settled the group.
    total_used_traffic: int
    # Usage actually accrued since the group's last settlement (sum of each
    # member's lifetime_used_traffic - usage_baseline) — this is what a settle
    # right now would charge, and what item 1 of the operator's feedback
    # asked to see prioritized over a lifetime/reset-prone counter.
    current_cycle_used_bytes: int
    # What settling right now would charge, at each member's effective rate —
    # the "why is balance 0 even though there's real usage" answer: nothing
    # gets charged until an operator explicitly settles or invoices.
    pending_amount: float
    next_due_at: datetime
    is_due: bool
    # Window variants for the list pages' date-picker — same contract as
    # CustomerWithBalance.balance_since above. None = no ?since= requested.
    balance_since: Optional[float] = None
    net_owed_since: Optional[float] = None


# ---- Account ---------------------------------------------------------------


class AccountCreateRequest(BaseModel):
    marzban_username: str = Field(min_length=3, max_length=32, pattern=r"^[a-zA-Z0-9_]+$")
    customer_id: Optional[int] = None
    group_id: Optional[int] = None
    role: AccountRole = AccountRole.primary
    rate_per_gb: Optional[float] = Field(default=None, ge=0.0)

    expire: Optional[int] = Field(default=None, ge=0, le=2147483647)  # unix timestamp, None = never expires
    # 10 PB, i.e. "no sane package is this big": an unbounded byte count here
    # reaches Marzban and every later usage calculation unchecked.
    data_limit: Optional[int] = Field(default=None, ge=0, le=10 * 1024 ** 5)  # bytes, None/0 = unlimited
    data_limit_reset_strategy: str = "no_reset"
    status: str = "active"
    note: Optional[str] = None

    # Pass-through to Marzban; if omitted, server fills MARZBAN_DEFAULT_PROXIES/INBOUNDS.
    proxies: Optional[dict[str, dict[str, Any]]] = None
    inbounds: Optional[dict[str, list[str]]] = None


class AccountRelationshipUpdate(BaseModel):
    customer_id: Optional[int] = None
    group_id: Optional[int] = None
    role: Optional[AccountRole] = None


class AccountingSyncedUpdate(BaseModel):
    synced: bool


class AccountBillingUpdate(BaseModel):
    rate_per_gb: Optional[float] = Field(default=None, ge=0.0)
    billing_mode: Optional[BillingMode] = None
    clear_rate: bool = False  # explicit clear, since rate_per_gb=None is ambiguous with "unset"
    # None = leave as-is. Gates sync_job.py's near-quota/near-expiry auto-queue
    # only — has no effect on anything else (settle, reset, manual next-plan).
    auto_renew_enabled: Optional[bool] = None


class AccountAdjustRequest(BaseModel):
    """One flexible endpoint for the 'کم/زیاد کردن زمان' live action.
    Deltas are relative (use a negative number to reduce); `set_*` fields win if provided."""

    # Bounded on both sides: these are typed by hand in a dialog, and a slip
    # of the keyboard otherwise writes an expiry in the year 40000 or a
    # package no panel can represent.
    extend_days: Optional[int] = Field(default=None, ge=-3650, le=3650)
    extend_gb: Optional[float] = Field(default=None, ge=-10240, le=10240, allow_inf_nan=False)
    set_expire: Optional[int] = Field(default=None, ge=0, le=2147483647)
    set_data_limit_gb: Optional[float] = Field(default=None, ge=0, le=10240, allow_inf_nan=False)
    note: Optional[str] = Field(default=None, max_length=500)
    # MONEY-ADJ-1 contract: set TRUE only by a caller that has ALREADY posted a
    # ledger charge covering the GB it is about to add (the dashboard's Adjust
    # section with "record a debt" checked; the bot's /extend with a gb
    # argument). The endpoint then raises `billed_data_limit` by exactly that
    # delta (clamped to the new data_limit), so the same GB cannot ALSO bill
    # again at the next prepay settle — the double-charge that hit account 39
    # for 300,000 T (adjust-charge 07-28 + identical settle-charge 08-10).
    # Without the flag the added GB stays pending and is billed by the next
    # settle (the "bill later"/comp path — visible either way). Ignored unless
    # extend_gb > 0; never applies to set_data_limit_gb (an absolute resize is
    # not a sale — see the Addendum-6 downsize invariant).
    bill_added_gb: bool = False


class AccountSettleRequest(BaseModel):
    """Settling posts a CHARGE (the debt becomes real/formal) — it is not, by
    itself, a record that payment was received. mark_paid additionally posts
    a matching credit in the same call, netting the balance back to 0
    (shown as settled, not owed) — for the common "they paid me right now"
    case, so the operator doesn't have to charge, then separately go find
    the payment-recording UI and type the same amount in by hand.

    pay_scope only matters when mark_paid=True — see GroupSettleRequest for
    the full explanation. "prior_only" credits just the balance that existed
    BEFORE this charge, leaving this cycle's new charge itself outstanding."""

    mark_paid: bool = False
    pay_scope: Literal["full", "prior_only"] = "full"


class AccountResetRequest(BaseModel):
    """Resets usage for a new cycle. `charge_amount`, if given, is posted as a
    charge against the account's customer (the dashboard suggests this amount
    for payg accounts — GET /api/accounts/{id}/invoice — but never posts it
    without the operator confirming/editing it first)."""

    charge_amount: Optional[float] = Field(default=None, ge=0, le=1_000_000_000, allow_inf_nan=False)
    note: Optional[str] = Field(default=None, max_length=500)


class AccountRead(BaseModel):
    id: int
    marzban_username: str
    # The customer-set nickname (shop bot) — shown in the panel alongside the
    # username; never a key, purely display.
    service_name: Optional[str] = None
    customer_id: Optional[int]
    group_id: Optional[int]
    role: AccountRole
    rate_per_gb: Optional[float]
    billing_mode: BillingMode
    used_traffic: int
    lifetime_used_traffic: int
    data_limit: Optional[int]
    expire: Optional[int]
    status: Optional[str]
    last_synced_at: Optional[datetime]
    auto_renew_enabled: bool
    created_at: datetime
    # Set = the operator reconciled this account's ledger against real usage.
    accounting_synced_at: Optional[datetime] = None


class AccountEventRead(BaseModel):
    """One entry of the per-account audit trail (AccountEvent) — the account
    inspector's History section shows these interleaved with ledger entries,
    so an operator can answer "what happened to this account?" in one place."""

    id: int
    account_id: int
    action: str
    detail: str
    date: datetime
    source: LedgerSource
    # Raw login username of the operator — web-sourced events only (see
    # LedgerRead.created_by).
    created_by: Optional[str] = None


class AccountRow(AccountRead):
    """Enriched shape for the accounts table — everything item 4/5/6/14 of the
    UI ask needs to sort/filter/display without the frontend re-deriving it
    from three other endpoints."""

    customer_name: Optional[str]
    group_name: Optional[str]
    effective_rate: float
    # Whether effective_rate resolves from an ACTUAL configured value somewhere
    # in the chain, vs. falling through to 0 because nothing was ever set. An
    # operator can legitimately price an account at 0 (comp/free) — that's
    # rate_configured=True, effective_rate=0, distinct from never-configured.
    rate_configured: bool
    # POSTED ledger balance scoped to this account alone — see
    # services.account_scoped_balance for exactly what counts. Prefer
    # net_owed for display; this is the "already invoiced" half of it.
    payer_balance: float
    # This account's own unbilled amount since its last settle. payer_balance
    # only reflects REAL posted charges, which for a grouped account stays 0
    # until the group is settled, so without this a member with heavy real
    # usage looks debt-free until then.
    pending_amount: float
    # THE number to display as "what do they owe me right now":
    # payer_balance + pending_amount. Showing those two side by side instead
    # made a customer who had just paid off their debt look like they still
    # owed the full unbilled amount (a 230,000 credit next to a 243,916
    # pending, when the honest answer is "13,916 owed"). Netting them is also
    # STABLE ACROSS SETTLING — settle moves an amount from pending into
    # payer_balance, leaving this figure unchanged, which is exactly right:
    # formalizing a bill doesn't change what someone owes.
    net_owed: float
    # How this account is ACTUALLY billed: its group's mode when it belongs to
    # one (group settle bills every member by the group's mode regardless of
    # their own field — see services.effective_billing_mode), else its own
    # billing_mode. Distinct from the raw `billing_mode` field above, which is
    # what's actually persisted and what the Billing section edits.
    effective_billing_mode: BillingMode
    monthly_avg_usage_gb: Optional[float]
    usage_confidence: Literal["insufficient_data", "preliminary", "full"]
    usage_sample_days: float
    # Where this account came from (owner ask 2026-10-24): "web" = minted by
    # the operator in this panel (detail = their login), "bulk" = a family
    # batch, "shop" = the customer-facing shop bot (detail = order ref),
    # "delegate" = delegate self-service, "sync" = adopted from Marzban
    # (never minted here). NULL only if derivation found nothing at all.
    created_via: Optional[Literal["web", "bulk", "shop", "delegate", "sync"]] = None
    created_via_detail: Optional[str] = None
    # True if a QueuedPlan with status='pending' exists for this account —
    # shown as a small badge in the accounts table so the operator can see at
    # a glance which accounts are covered.
    has_next_plan: bool = False
    # Window variants for the list pages' date-picker — same contract as
    # CustomerWithBalance.balance_since above (posted-in-window + current
    # pending for the net). None = no ?since= requested.
    payer_balance_since: Optional[float] = None
    net_owed_since: Optional[float] = None


# ---- Next Plan (Queued Plan) -----------------------------------------------


class NextPlanRequest(BaseModel):
    """Queue a plan to activate when the current plan ends."""

    data_limit_gb: float = Field(gt=0, le=10240, allow_inf_nan=False, description="Package size in GB")
    duration_days: int = Field(gt=0, le=365, description="Duration in days from activation")
    # None = keep whatever billing_mode the account has at activation time.
    billing_mode: Optional[BillingMode] = None


class NextPlanRead(BaseModel):
    """Response shape for a queued plan."""

    id: int
    account_id: int
    data_limit_gb: float
    duration_days: int
    billing_mode: Optional[BillingMode]
    status: str
    created_at: datetime
    activated_at: Optional[datetime]


# ---- Ledger ---------------------------------------------------------------


class LedgerCreate(BaseModel):
    type: LedgerType
    # NaN slips past the router's `amount <= 0` check (every comparison with
    # NaN is False) and would poison every balance it is summed into.
    amount: float = Field(gt=0, allow_inf_nan=False)
    customer_id: Optional[int] = None
    group_id: Optional[int] = None
    account_id: Optional[int] = None
    note: Optional[str] = None
    source: LedgerSource = LedgerSource.web
    # Optional, caller-supplied GB for manual CHARGE entries (e.g. a recovery
    # charge for a known package size posted by hand). Only meaningful on
    # charges; a credit carrying GB would be nonsense. consumed_gb is
    # deliberately NOT inputtable — it is derived from live meter state by
    # the codebase's own billing flows, never declared (see
    # models.LedgerEntry.consumed_gb).
    gb_amount: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)


class LedgerRead(BaseModel):
    id: int
    type: LedgerType
    amount: float
    date: datetime
    customer_id: Optional[int]
    group_id: Optional[int]
    account_id: Optional[int]
    note: Optional[str]
    source: LedgerSource
    gb_amount: Optional[float] = None
    consumed_gb: Optional[float] = None
    consumed_amount: Optional[float] = None
    # Raw login username of the operator who posted it — set on web-sourced
    # rows only (sync/bot/shop/delegate carry their own source label).
    created_by: Optional[str] = None
    # Void stamp (see models.LedgerEntry's void block) — NULL while the entry
    # is live. Voided rows are excluded from every balance/sum but stay
    # visible in listings, struck through with their reason.
    voided_at: Optional[datetime] = None
    voided_by: Optional[str] = None
    void_reason: Optional[str] = None


class ShopBindClaimRequest(BaseModel):
    """Body of POST /api/shop/bind-claim — bind a customer by the identity
    the operator KNOWS (@username and/or exact display name); the bot fills
    in the numeric telegram id on the customer's first message. At least one
    of the two is required, and they are mutually reinforcing, not either/or
    (sending both tightens the match)."""

    customer_id: int
    telegram_username: Optional[str] = Field(default=None, max_length=64)
    display_name: Optional[str] = Field(default=None, max_length=100)


class ShopBindClaimRead(BaseModel):
    id: int
    customer_id: int
    telegram_username: Optional[str] = None
    display_name: Optional[str] = None
    created_at: datetime
    claimed_at: Optional[datetime] = None
    claimed_telegram_id: Optional[int] = None


class ShopBotPayDebtRequest(BaseModel):
    """POST /api/shop/bot/pay-debt-from-wallet — pay the linked customer's
    reseller-ledger debt OUT of the shop wallet (the single sanctioned
    cross-system write; council 2026-10-24). amount omitted = pay as much as
    the wallet and the debt allow."""

    telegram_id: int
    amount: Optional[int] = Field(default=None, gt=0, le=1_000_000_000)


class ShopBotPayDebtResult(BaseModel):
    paid: int
    wallet_balance: int
    ledger_debt: float


class LedgerVoidRequest(BaseModel):
    """Body of POST /api/ledger/{id}/void — the reason is mandatory and
    becomes part of the row's permanent stamp (NOT a free-text note the
    operator can skip: a voided deposit with no "why" is how the next audit
    session turns into archaeology)."""

    reason: str = Field(min_length=3, max_length=300)


class LedgerVoidResult(BaseModel):
    """Response of void/unvoid — the stamped entry plus the owning scope's
    posted balance measured BEFORE and AFTER the change, so the operator sees
    exactly what the void did to the books in the same response that did it."""

    entry: LedgerRead
    scope: Literal["customer", "group", "account"]
    scope_id: int
    scope_balance_before: float
    scope_balance_after: float


class BalanceRead(BaseModel):
    entity_type: Literal["customer", "group", "account"]
    entity_id: int
    total_charge: float
    total_credit: float
    balance: float  # total_charge - total_credit; positive = they owe us
    # GB billed (sold) and GB of actual usage attributed to charges within
    # the same window/scope as `balance`. NULL means "no charge in this
    # window carries a known GB figure" (entries predating GB tracking, or
    # manual money-only entries) — displayed as "—", never as 0.
    gb_charged: Optional[float] = None
    gb_consumed: Optional[float] = None
    # Toman equivalents, same window/scope:
    #   charged_amount  — gross sum of charge amounts (NOT netted against
    #                     credits; every charge counts, even GB-less legacy
    #                     ones).
    #   consumed_amount — the consumed GB valued at each charge's own rate,
    #                     recorded at charge time. An estimate of what the
    #                     consumed data was worth, NOT what they owe.
    consumed_amount: Optional[float] = None
    charged_amount: Optional[float] = None
    # Gross sum of credit (payment) amounts in the same window/scope, riding
    # the same `since` boundary as the figures above. Pairs with
    # charged_amount so a settle+payment pair reads as "charged X /
    # credited X" instead of the payment vanishing into the netted balance.
    # None = no credit row in this window — displayed as "—", never as 0.
    credited_amount: Optional[float] = None
    # Live, window-independent (exactly like the money pending figure):
    # usage accrued since each account's current meter epoch started that no
    # charge has attributed yet. The GB sibling of "not invoiced yet".
    gb_pending: Optional[float] = None
    # The money sibling of gb_pending — accrued usage not yet invoiced, at
    # the current effective rate. Same window-blind "right now" semantics:
    # usage can't be attributed to a time sub-range (Marzban exposes no
    # per-interval bytes), so this does not respect `since` either. Shown
    # next to gb_pending so the widget states the full picture of a period:
    # "posted 43,288 + accruing 153,115", not just the settled slice.
    pending_amount: Optional[float] = None
    # What the scope owes FROM `since` including what has not been invoiced yet:
    # balance (posted in the window) + pending_amount (window-blind, open
    # cycle). The headline number — `balance` alone left out an unbilled
    # package and read lower than «Owes now» for the same account.
    net_owed: Optional[float] = None
    # GB that is BILLABLE but not invoiced yet (whole unbilled package for
    # prepay, metered usage for payg) — the GB sibling of pending_amount.
    # gb_pending (live usage) is a different quantity; don't pair it with money.
    pending_gb: Optional[float] = None
    # How many charges the window holds, how many of them carry a GB figure,
    # and the money of just those — so «5 GB charged» can say it covers 1 of 3
    # charges instead of sitting next to the money of all three.
    charge_count: Optional[int] = None
    charge_count_with_gb: Optional[int] = None
    charged_amount_gb_known: Optional[float] = None
    # The scope's REAL posted balance right now, window-blind (identical to
    # calling this endpoint with no `since` at all). Exists so a `since`
    # window can never be misread as "the balance": a payment that happens
    # to land inside the window but actually settles charges from BEFORE it
    # makes `balance`/`net_owed` swing negative (looks like a refund owed)
    # even though, all-time, the scope still owes money. Equal to `balance`
    # when `since` was not provided.
    all_time_balance: float = 0.0
    # all_time_balance - balance: what was already posted (owed or in
    # credit) before `since`, i.e. this window's opening line. Zero when
    # `since` was not provided; nonzero is the signal that a credit or
    # charge inside the window is actually settling something from outside
    # it (the exact shape that made a real customer's window read as a
    # 381,472T refund owed to them when their real balance was +140,335T).
    carried_over_balance: float = 0.0


# ---- Bulk ("family") account creation ----------------------------------


class BulkAccountCreateRequest(BaseModel):
    """One base name + a count, expanded into base1, base2, … — the "family
    package" flow (one operator instruction, N identical accounts).

    Plan size is expressed in DAYS and GB here, not as the absolute unix
    `expire` AccountCreateRequest takes. Both front-ends already convert
    days -> timestamp themselves, and doing it once here instead of once per
    item is what guarantees every account in a batch carries the exact same
    expiry rather than drifting by however long the batch took to run.
    """

    # Two chars minimum so a stray single keystroke can't quietly claim a huge
    # namespace. The max leaves room for the numeric suffix; the real check is
    # bulk_accounts.validate_base_name, which knows the batch's highest index.
    base_name: str = Field(min_length=2, max_length=28, pattern=r"^[a-zA-Z0-9_]+$")
    count: int = Field(ge=1, le=MAX_BULK_COUNT)
    # None = continue from the highest existing suffix for this base name.
    # Set = use exactly these numbers; names already taken are reported as
    # skipped rather than shifting the rest along (see plan_bulk_usernames).
    start_index: Optional[int] = Field(default=None, ge=1, le=MAX_NAME_INDEX)

    customer_id: Optional[int] = None
    group_id: Optional[int] = None
    # With neither customer_id nor group_id, the batch is given ONE new (or
    # same-named existing) "family" customer named after the base name — an
    # ownerless account can't be billed (settle refuses it, the monthly job
    # skips it) and used to end up as N separate one-account customers once
    # sync adopted it. True opts out deliberately (test/one-off accounts).
    unassigned: bool = False
    role: AccountRole = AccountRole.primary
    rate_per_gb: Optional[float] = Field(default=None, ge=0.0)

    # None = never expires / unlimited, matching Marzban's own semantics for
    # expire=None and data_limit=None. Not 0 — 0 would mean "already expired".
    expire_days: Optional[int] = Field(default=None, ge=1, le=3650)
    data_limit_gb: Optional[float] = Field(default=None, gt=0.0, le=10240.0)
    data_limit_reset_strategy: str = "no_reset"
    status: str = "active"
    note: Optional[str] = None

    proxies: Optional[dict[str, dict[str, Any]]] = None
    inbounds: Optional[dict[str, list[str]]] = None

    # Off only for a caller that wants the links in the HTTP response without
    # filling the operator's chat (e.g. re-running a preview-driven flow).
    notify: bool = True

    # Applied to every account created in this batch. Default False since
    # 2026-10-27 (auto-renew is opt-IN now) - see Account.auto_renew_enabled.
    auto_renew_enabled: bool = False

    # 2026-11-30 (owner: «توی پنل اکانت نمیشه ساخت»): the batch flow only makes
    # base1, base2, ... — there was no way to make ONE account with an exact
    # name from the panel. exact_name=True creates exactly `base_name` (count
    # must be 1); everything else (customer, QR to the operator chat, plan,
    # tracking) is the same code path as a batch.
    exact_name: bool = False
    # What the account is billed as from its first second. payg is created in
    # payg's standard shape directly (no expiry, 300 GiB cap; data_limit_gb and
    # expire_days are ignored) instead of the old create-as-prepay-then-flip,
    # which is what produced the phantom package charge on niroo_shayan.
    billing_mode: BillingMode = BillingMode.prepay

    @model_validator(mode="after")
    def _exact_name_rules(self):
        if self.exact_name:
            if self.count != 1:
                raise ValueError("exact_name creates exactly one account: count must be 1")
            if len(self.base_name) < 3:
                raise ValueError("Marzban usernames need at least 3 characters")
        return self


class BulkAccountPlannedName(BaseModel):
    index: int
    marzban_username: str
    already_exists: bool


class BulkAccountPreview(BaseModel):
    """What POST /bulk would do, without doing it. Exists so the operator sees
    the exact usernames before N irreversible Marzban creates, rather than
    after."""

    base_name: str
    start_index: int
    names: list[BulkAccountPlannedName]
    will_create: int
    will_skip: int


class BulkAccountItem(BaseModel):
    marzban_username: str
    # created           — exists in Marzban AND tracked locally
    # skipped_exists    — the name was already taken; nothing was done
    # created_untracked — created in Marzban but the local row failed to save.
    #                     Needs operator attention: the account is live and
    #                     billable but invisible to this dashboard until the
    #                     sync job adopts it.
    # failed            — nothing was created
    status: Literal["created", "skipped_exists", "created_untracked", "failed"]
    account_id: Optional[int] = None
    subscription_url: Optional[str] = None
    error: Optional[str] = None


class BulkAccountCreateResult(BaseModel):
    base_name: str
    start_index: int
    requested: int
    created: int
    skipped: int
    failed: int
    items: list[BulkAccountItem]
    # False when BOT_TOKEN/BOT_ADMIN_CHAT_ID aren't configured or notify=False
    # — the accounts still exist, the QR messages just aren't coming, and the
    # caller needs to say so rather than let the operator wait for a chat that
    # stays silent.
    notifications_queued: bool
    # Set when the batch stopped early because Marzban became unreachable
    # mid-run. Everything before it was still really created.
    aborted_reason: Optional[str] = None
    # The customer the batch's accounts were attached to (the given one, or
    # the family customer created/reused by default); None when unassigned or
    # attached to a group.
    customer_id: Optional[int] = None
    customer_name: Optional[str] = None
    # Things the operator must act on even though the batch "succeeded" — e.g.
    # the family customer couldn't be set up so some accounts are unowned.
    warnings: list[str] = []


# ---- Self-serve shop ----------------------------------------------------
#
# Every monetary field here is WHOLE TOMAN as an int, matching the shop
# models. Do not widen any of them to float to "match the rest of the API" —
# the reseller ledger's floats and the wallet's ints are different quantities
# (see the shop section header in models.py), and a float wallet balance
# drifts away from the sum of the entries the customer can see.


class ShopSettingsRead(BaseModel):
    id: int
    is_open: bool
    price_per_gb: int
    min_gb: float
    max_gb: float
    plan_duration_days: int
    card_number: Optional[str]
    card_holder: Optional[str]
    username_prefix: str
    min_topup: int
    max_topup: int
    shop_name: Optional[str] = None
    support_handle: Optional[str] = None
    approval_eta_minutes: int = 30
    provisional_enabled: bool = True
    provisional_gb: float = 1.0
    provisional_hours: int = 24
    trial_enabled: bool = False
    trial_gb: float = 1.0
    trial_hours: int = 24
    payg_enabled: bool = False
    payg_rate_per_gb: Optional[int] = None
    # Parsed from the TEXT column's JSON (the router decodes before
    # responding). Empty/None = unselected = Marzban's own panel defaults.
    shop_inbound_tags: Optional[list[str]] = None


class ShopSettingsUpdate(BaseModel):
    # Every field optional, and the router applies only the ones actually
    # sent (`exclude_unset`) — a PATCH that omits price_per_gb must not reset
    # the price to a default.
    is_open: Optional[bool] = None
    price_per_gb: Optional[int] = Field(default=None, ge=0)
    min_gb: Optional[float] = Field(default=None, gt=0)
    max_gb: Optional[float] = Field(default=None, gt=0, le=10240)
    plan_duration_days: Optional[int] = Field(default=None, ge=1, le=3650)
    card_number: Optional[str] = Field(default=None, max_length=64)
    card_holder: Optional[str] = Field(default=None, max_length=100)
    username_prefix: Optional[str] = Field(default=None, min_length=2, max_length=12, pattern=r"^[a-zA-Z0-9_]+$")
    min_topup: Optional[int] = Field(default=None, ge=0)
    max_topup: Optional[int] = Field(default=None, ge=1)
    shop_name: Optional[str] = Field(default=None, max_length=60)
    # Stored without the leading @ — the bot adds it. Accepting one and
    # stripping it means an operator who types @myshop and one who types
    # myshop get the same working link, instead of one of them shipping
    # "@@myshop" to every customer.
    support_handle: Optional[str] = Field(default=None, max_length=40)
    # Capped at a day: this is a promise shown to someone who has already sent
    # money, and "we'll look at it within a week" is not a promise that keeps
    # anyone waiting — it loses the sale outright.
    approval_eta_minutes: Optional[int] = Field(default=None, ge=1, le=1440)
    provisional_enabled: Optional[bool] = None
    # Deliberately small caps: this is service given away before any money is
    # confirmed, so the most a mistyped settings page can cost is a few GB.
    provisional_gb: Optional[float] = Field(default=None, gt=0, le=20)
    provisional_hours: Optional[int] = Field(default=None, ge=1, le=168)
    trial_enabled: Optional[bool] = None
    trial_gb: Optional[float] = Field(default=None, gt=0, le=100)
    trial_hours: Optional[int] = Field(default=None, ge=1, le=720)
    payg_enabled: Optional[bool] = None
    payg_rate_per_gb: Optional[int] = Field(default=None, ge=0)
    # Panel-picked Marzban inbound tags for shop-created accounts; validated
    # against the server's LIVE inbounds in the router before persisting.
    shop_inbound_tags: Optional[list[str]] = None


class ShopUserRead(BaseModel):
    id: int
    telegram_id: int
    telegram_username: Optional[str]
    display_name: Optional[str]
    phone: Optional[str]
    customer_id: Optional[int]
    is_blocked: bool
    balance: int
    created_at: datetime
    last_seen_at: Optional[datetime]


class ShopUserUpdate(BaseModel):
    is_blocked: Optional[bool] = None
    customer_id: Optional[int] = None
    display_name: Optional[str] = Field(default=None, max_length=100)
    phone: Optional[str] = Field(default=None, max_length=32)


class ShopWalletEntryRead(BaseModel):
    id: int
    shop_user_id: int
    type: ShopWalletEntryType
    amount: int  # signed
    note: Optional[str]
    topup_id: Optional[int]
    order_id: Optional[int]
    created_at: datetime


class ShopWalletAdjustRequest(BaseModel):
    # Signed, and no ge/le bound beyond sanity: a manual correction sometimes
    # legitimately has to be large (refunding a mistaken 5,000,000 T credit).
    # The router rejects exactly zero, which is the only value that is always
    # a mistake.
    amount: int = Field(ge=-1_000_000_000, le=1_000_000_000)
    note: Optional[str] = Field(default=None, max_length=200)


class ShopTopupRead(BaseModel):
    id: int
    shop_user_id: int
    claimed_amount: int
    approved_amount: Optional[int]
    receipt_file_id: Optional[str]
    receipt_text: Optional[str] = None
    status: ShopTopupStatus
    reject_reason: Optional[str]
    created_at: datetime
    reviewed_at: Optional[datetime]
    # The code the customer was given and will quote back. Shown in the
    # operator's pending list so a "what happened to A7K2?" message can be
    # answered by scanning the screen rather than searching.
    reference_code: Optional[str] = None
    # Set when this payment was sent FOR a plan: approving it delivers that
    # plan too. The operator needs to see the difference, because approving a
    # short amount leaves the customer waiting for a subscription.
    order_id: Optional[int] = None
    # Denormalised for display so the dashboard's pending list doesn't need a
    # second request per row to say who it's from.
    telegram_id: Optional[int] = None
    display_name: Optional[str] = None


    # True = designated by the customer as a debt payment: approval posts a
    # ledger credit, not wallet credit.
    for_debt: bool = False

class ShopTopupDecision(BaseModel):
    # None on approve = credit exactly what the customer claimed. Set it to
    # credit a different figure when the receipt disagrees with the claim.
    amount: Optional[int] = Field(default=None, gt=0)
    reason: Optional[str] = Field(default=None, max_length=200)


class ShopOrderRead(BaseModel):
    id: int
    shop_user_id: int
    data_limit_gb: float
    duration_days: int
    price: int
    status: ShopOrderStatus
    account_id: Optional[int]
    marzban_username: Optional[str]
    error: Optional[str]
    created_at: datetime
    delivered_at: Optional[datetime]
    is_provisional: bool = False
    telegram_id: Optional[int] = None
    display_name: Optional[str] = None


# ---- shop bot (scoped key, not the dashboard JWT) ----


class ShopBotSessionRequest(BaseModel):
    telegram_id: int
    telegram_username: Optional[str] = Field(default=None, max_length=64)
    display_name: Optional[str] = Field(default=None, max_length=100)


class ShopBotPhoneRequest(BaseModel):
    telegram_id: int
    # Whatever Telegram's own contact-share button hands back — not
    # normalised or validated beyond a sane length, since this is only ever
    # for the operator to look at, never dialled by code.
    phone: str = Field(min_length=5, max_length=32)


class ShopBotSession(BaseModel):
    shop_user_id: int
    is_blocked: bool
    balance: int
    is_open: bool
    price_per_gb: int
    min_gb: float
    max_gb: float
    plan_duration_days: int
    card_number: Optional[str]
    card_holder: Optional[str]
    min_topup: int
    max_topup: int

    # Who the customer is buying from. A shop with no name and no reachable
    # human is indistinguishable from every other bot asking for a card
    # transfer, which is the whole competitive problem.
    shop_name: Optional[str] = None
    support_handle: Optional[str] = None
    # The promise made about how long approval takes. Sent to the bot rather
    # than hardcoded there so the operator can change what they promise
    # without a redeploy of a separate process.
    approval_eta_minutes: int = 30

    # The customer's reseller-ledger debt (MoneyBook net_owed of the linked
    # Customer — posted + not-yet-invoiced; exactly the panel's «Owes now»),
    # 0.0 when this shop user is not linked. Displayed next to the wallet;
    # the bot's spendable figure = max(0, balance − ledger_debt). READ-ONLY:
    # nothing about the wallet ever writes it and vice versa (council
    # 2026-10-24 — routed books, no transfers).
    ledger_debt: float = 0.0
    # Per-customer split of ledger_debt, ONLY when more than one linked customer
    # owes (family on one Telegram): [{"name": ..., "debt": ...}].
    debt_breakdown: list[dict] = []
    # False = at least one account behind this debt was not reconciled, so the
    # number is an estimate and the bot says so.
    debt_exact: bool = True

    # Whether to show the trial button at all, and whether THIS customer can
    # still take it. Two separate booleans on purpose: "the shop doesn't offer
    # trials" and "you have already had yours" need different sentences, and a
    # single flag would make the button vanish for returning customers with no
    # explanation of where it went.
    trial_enabled: bool = False
    trial_available: bool = False
    trial_gb: float = 0.0
    trial_hours: int = 0

    # T2 menu rebuild (2026-11-06): lets the bot draw its context-adaptive
    # menu from ONE session call. has_accounts = this person has (or had) a
    # service — the same predicate that keeps the trial away from existing
    # customers — so the buy button can read «خرید / تمدید» and the
    # separate-service button can appear on the buy screen. has_payg_service
    # = they already hold a metered retail service, so the bot never offers
    # starting a second one. Both READ-ONLY; neither changes any money path.
    has_accounts: bool = False
    has_payg_service: bool = False
    # The name of the account a plain purchase would EXTEND (the customer's
    # own nickname, else the panel username) — the buy screen says «این خرید
    # به سرویس «X» اضافه می‌شود» instead of leaving "which account?" open
    # (owner question 2026-11-18). None = nothing extendable: a plain buy
    # will create a NEW service (force_new always does).
    renewable_label: Optional[str] = None
    # Capability bit: this backend accepts ShopBotPurchaseRequest.
    # target_account_id. An OLD backend silently drops the unknown field, so
    # the bot sends it only when this is True (absent -> False -> old flow).
    per_account_renewal: bool = False

    # Whether to show the "📊 سرویس مصرفی" button — off whenever the operator
    # hasn't set a payg rate, same convention as trial_enabled above.
    payg_enabled: bool = False
    # The real configured rate, so the bot's own intro text can state it
    # honestly instead of omitting it or guessing (standing rule: no
    # fabricated numbers in user-facing copy). 0 whenever payg_enabled is
    # False — never read in that case.
    payg_rate_per_gb: int = 0

    # Whether we already have their phone number — lets the bot ask exactly
    # once (after they've actually bought something, never on /start; see
    # take_trial/_confirm_wallet_purchase in handlers/shop.py) instead of
    # re-prompting every session.
    phone: Optional[str] = None


class ShopBotOrderAction(BaseModel):
    """Who the action is for.

    The bot key proves a request came from the shop bot; it says nothing about
    WHICH customer it is for. Anything addressed by order id therefore carries
    the asker's telegram_id too, so a wrong id in the bot can only ever act on
    that customer's own orders.
    """

    telegram_id: int


class ShopBotPurchaseRequest(BaseModel):
    # The customer-chosen Marzban username for a NEW service (optional;
    # pattern-validated here, availability-checked against the live panel in
    # the router). Empty = the auto shop{id} name.
    marzban_username: Optional[str] = Field(default=None, max_length=30)

    telegram_id: int
    # Bounded here as well as in shop_service.validate_purchase_request: this
    # stops an absurd value (1e9 GB) reaching the pricing multiplication at
    # all, while the service-level check enforces the operator's own,
    # narrower min/max that can change at runtime.
    data_limit_gb: float = Field(gt=0, le=10240)
    # "ساخت سرویس جدید (جدا از فعلی)" in the bot: skip the renewal-in-place
    # lookup so this purchase always mints a brand-new account, even for a
    # customer who already has one (owner decision 2026-10-22).
    force_new_service: bool = False
    # Per-account renewal: extend exactly THIS one of the customer's own
    # services (None = whichever renewable_account picks, as before). Must be
    # the customer's own live service; never combined with force_new_service.
    target_account_id: Optional[int] = None
    # The customer's own name for the service this purchase creates/extends,
    # asked optionally in the bot's purchase flow. Applied to the account at
    # delivery; stripped/capped in the service layer.
    service_name: Optional[str] = Field(default=None, max_length=40)


class ShopPurchaseResult(BaseModel):
    order_id: int
    marzban_username: Optional[str]
    data_limit_gb: float
    duration_days: int
    price: int
    subscription_url: Optional[str]
    balance: int
    status: ShopOrderStatus


class ShopAutoRenewResult(BaseModel):
    """Response for the "⚡ تمدید خودکار" button — same purchase-result shape
    as ShopPurchaseResult plus what the bot needs to decide which of the two
    reply texts to show (plain success, or the negative-balance framing)."""

    order_id: int
    marzban_username: Optional[str]
    data_limit_gb: float
    duration_days: int
    price: int
    subscription_url: Optional[str]
    balance: int
    status: ShopOrderStatus
    went_negative: bool
    owed: int  # max(0, -balance) — 0 when went_negative is False
    # shop_service.DEBT_SUSPEND_AFTER_DAYS, echoed back so the bot's copy
    # never has to hardcode a number that only the backend owns.
    grace_days: int


class ShopPaygStartRequest(BaseModel):
    telegram_id: int
    telegram_username: Optional[str] = None
    display_name: Optional[str] = None
    # Optional customer-chosen Marzban username (Latin 3-30); pattern- and
    # availability-checked in the router, same as the package-buy flow.
    marzban_username: Optional[str] = Field(default=None, max_length=30)


class ShopPaygStartResult(BaseModel):
    """Response for the "📊 سرویس مصرفی" button — no data_limit_gb/
    duration_days to report, since a payg service has neither."""

    order_id: int
    marzban_username: Optional[str]
    subscription_url: Optional[str]
    status: ShopOrderStatus


class ShopBotTopupRequest(BaseModel):
    telegram_id: int
    claimed_amount: int = Field(gt=0, le=1_000_000_000)
    receipt_file_id: Optional[str] = Field(default=None, max_length=256)
    # Alternative to receipt_file_id, never both (the bot sends exactly one —
    # see handlers/shop.py). A typed tracking code, not free text: the bot
    # itself rejects anything that doesn't look like one before ever calling
    # this endpoint (see _looks_like_receipt_text), but the cap here is the real
    # backstop since nothing about this field is trusted just because it came
    # from the bot process.
    receipt_text: Optional[str] = Field(default=None, max_length=300)
    # The customer DESIGNATED this payment as a debt payment («پرداخت بدهی
    # صورت‌حساب») in the bot's ask — approving posts a LEDGER credit instead
    # of wallet credit. Only legal with no order_id (an order is a wallet
    # purchase by definition) and only when a linked debt actually exists.
    for_debt: bool = False
    # The plan this payment was sent FOR, when the customer chose first.
    # Approving such a top-up credits the wallet AND delivers the plan, so the
    # customer never has to come back and place the order a second time.
    # None = a plain wallet top-up, which is still supported for anyone who
    # wants to pre-load credit.
    order_id: Optional[int] = None


class ShopOrderIntent(BaseModel):
    """What the bot needs after the customer picks a volume but before any
    money moves — enough to choose between a one-tap confirm and a payment
    request, without a second round-trip."""

    order_id: int
    data_limit_gb: float
    duration_days: int
    price: int
    balance: int
    # Never negative: a wallet that more than covers the plan yields 0 here and
    # `payable_from_wallet` true. Showing a customer a negative amount owed was
    # one of the concrete defects in the previous flow.
    shortfall: int
    payable_from_wallet: bool
    # True when this order will MINT a new Marzban user (vs extend the
    # customer's existing one) — the bot asks for a chosen username only
    # then; extensions cannot rename.
    creates_new: bool = False
    # The service a targeted renewal extends, in the customer's own words
    # (nickname, else the username) - so the confirm screen can say which one.
    target_label: Optional[str] = None
    card_number: Optional[str] = None
    card_holder: Optional[str] = None
    approval_eta_minutes: int


class ShopBotAccountRow(BaseModel):
    # One row per service shown in «سرویس‌های من». order_id is None and
    # source is "linked" for an account the customer owns OUTSIDE the shop
    # (an operator-created account reached through the customer link — see
    # models.Customer.shop_user_id); "shop" rows are the self-serve orders,
    # which keep their order_id. The two can describe the SAME account when
    # an operator-linked customer bought a renewal through the shop — the
    # router dedupes by account, preferring the shop row.
    order_id: Optional[int] = None
    source: str = "shop"
    # The account id the row describes — the bot's per-service rename button
    # targets it (POST /api/shop/bot/accounts/{id}/name).
    account_id: Optional[int] = None
    service_name: Optional[str] = None
    marzban_username: str
    data_limit_gb: float
    used_traffic: int
    data_limit: Optional[int]
    expire: Optional[int]
    status: Optional[str]
    subscription_url: Optional[str]
    created_at: datetime
    # True only on the ONE row a «تمدید» purchase would actually extend
    # (shop_service.renewable_account). The renew purchase path has no
    # per-account target, so the bot shows its renew button on this card
    # only — on a multi-service customer every other card would otherwise
    # promise «renew this» and extend a different service.
    renews_here: bool = False
    # A volume purchase can be added to THIS service (alive, not metered, has
    # a data cap). Drives the renew button on every card that can take it.
    can_renew: Optional[bool] = None
    # The standing per-account auto-renew flag (sync job's opt-in gate —
    # 2026-10-27). None only from an ancient backend. Exposed so the bot's
    # «⋯ بیشتر» panel can SHOW the state and offer the customer-side toggle
    # (until 2026-11-18 only the operator could flip it).
    auto_renew_enabled: Optional[bool] = None
    # Whether the «تمدید خودکار» action can work for this row — the SAME rule
    # shop_service.auto_renew_account refuses on: a shop-wallet feature, never
    # for an account an operator-managed customer owns (customer_id set, even
    # when the customer also bought through the shop) and never for a
    # disabled/deleted one. None = not computed (old backend): the bot then
    # falls back to its own guess.
    auto_renew_ok: Optional[bool] = None
    auto_renew_enabled: Optional[bool] = None


class ShopBotAutoRenewToggleRequest(BaseModel):
    telegram_id: int
    enabled: bool


# ── shop-bot link for EXISTING customers (operator-created accounts) ──────


class ShopLinkInviteRequest(BaseModel):
    """Operator-only (POST /api/shop/link-invite). Binds the invite to the
    customer it names — eligibility (prepay, not a group rep, not already
    linked, no live pending invite) is enforced in the router so each 409 can
    name the rule that refused it, not a generic validation error."""
    customer_id: int


class ShopLinkInviteRead(BaseModel):
    """Response of POST /api/shop/link-invite — mirrors the delegate invite
    response's shape minus the delegate row it doesn't have: the customer is
    the row."""
    customer_id: int
    customer_name: str
    invite_url: str
    claim_expires_at: datetime


class ShopLinkState(BaseModel):
    """GET /api/shop/link/{customer_id} — everything the panel's Shop-bot
    card renders in one response: which of the three states (not_linked /
    pending / linked) the customer is in, plus whatever that state displays.
    invite_url is populated ONLY while a pending invite exists (same rule as
    DelegateRead.invite_url — a claimed link is a dead link)."""
    customer_id: int
    customer_name: str
    status: str  # "not_linked" | "pending" | "linked"
    invite_url: Optional[str] = None
    claim_expires_at: Optional[datetime] = None
    linked_telegram_id: Optional[int] = None
    linked_at: Optional[datetime] = None
    accounts_linked: int = 0
    # Payg preview (2026-10-24): can this customer be linked as-is, via the
    # one-click convert, or not until their group is flipped? Populated on
    # every state; has_payg is False for linked customers by the invariant
    # (the prepay->payg flip guard refuses linked customers).
    has_payg: bool = False
    # Sum of the standalone payg accounts' pending (accrued, unbilled) — what
    # the one-click conversion will charge, approximately.
    payg_pending_amount: float = 0.0
    # Payg coming from GROUPS the customer's accounts belong to: not
    # convertible here (flipping a group reprices every member — a decision
    # the operator makes in the group's own settings, not inside a bind).
    payg_group_names: list[str] = []
    # The customer's whole debt now (posted + not yet invoiced) - what «Owes now» shows.
    owed_now: float = 0.0
    linked_telegram_username: Optional[str] = None
    linked_display_name: Optional[str] = None
    also_linked_customers: list[str] = []
    # The operator's pending bind-by-identity claim (2026-10-24): what they
    # typed instead of a numeric telegram id, waiting for the customer's
    # first message to the bot to complete the bind. NULL = no pending claim.
    bind_claim_username: Optional[str] = None
    bind_claim_display_name: Optional[str] = None
    bind_claim_created_at: Optional[datetime] = None
    # A payg customer's claim never binds by itself: when the person writes to
    # the bot, only their numeric id/name is recorded here for the operator's
    # one-click settle+convert+link (the id comes from their own message).
    bind_claim_arrived_telegram_id: Optional[int] = None
    bind_claim_arrived_name: Optional[str] = None
    bind_claim_arrived_username: Optional[str] = None


class ShopTelegramBindRequest(BaseModel):
    """POST /api/shop/link/{customer_id}/telegram — the operator types the
    customer's Telegram id straight into the panel, skipping the invite-link
    round-trip. The bot then knows which accounts belong to which Telegram
    user exactly as if the customer had claimed an invite."""
    telegram_id: int = Field(gt=0)
    telegram_username: Optional[str] = None
    display_name: Optional[str] = None
    # (2026-10-24) One-click "settle + convert + link" for payg customers:
    # settles each standalone payg account's accrued usage (posts the charge),
    # flips it to prepay (through the same guarded endpoint as the panel's
    # billing editor — including the D21 neutralization), THEN binds. Without
    # the flag a payg customer is still refused (the two-economies rule).
    convert_payg: bool = False

class ShopTelegramBindResult(BaseModel):
    customer_id: int
    customer_name: str
    linked_telegram_id: int
    accounts_linked: int = 0
    # Whether the confirmation DM actually landed. False is NOT an error —
    # a customer who has never pressed /start on the shop bot cannot be
    # messaged yet (Telegram refuses bot-initiated contact); the binding
    # still works and they see everything on their first /start.
    notification_delivered: bool = False
    notification_note: Optional[str] = None
    # How many standalone payg accounts were settled+converted as part of
    # this bind (convert_payg=True), and the total charge posted for their
    # accrued usage — the operator sees exactly what the conversion billed.
    converted_payg_accounts: int = 0
    settled_amount: float = 0.0

class ShopBotServiceNameRequest(BaseModel):
    """shopbot only (POST /api/shop/bot/accounts/{id}/name): the customer names
    their own service. An empty/whitespace name CLEARS it."""
    telegram_id: int
    name: str = ""


class ShopBotClaimLinkRequest(BaseModel):
    """shopbot only (POST /api/shop/bot/claim-link): bind the tapping user's
    Telegram account to the customer whose invite token the deep link
    carried. Same shape as DelegateClaimRequest — the token is the only
    credential, the bot key only proves the request came from shopbot."""
    token: str
    telegram_id: int
    telegram_username: Optional[str] = None


class ShopBotClaimLinkResult(BaseModel):
    """What the bot's welcome message needs right after a successful claim:
    whose service got linked, and how many of their live accounts the
    customer will now see in «سرویس‌های من»."""
    customer_name: str
    accounts_linked: int


# ══════════════════════════════════════════════════ delegated self-service
# See models.py's Delegate docstring for the trust-boundary reasoning.


class DelegateCreateRequest(BaseModel):
    """Operator-only (POST /api/delegate). Exactly one of customer_id/
    group_id when CREATING — enforced in the router, not here, so the 400
    can name which rule was broken rather than pydantic's generic
    validation error.

    Upserts by telegram_id, but PARTIALLY on an existing row: the router
    only touches fields actually present in the request
    (`exclude_unset=True`), so a caller that sends just {telegram_id,
    credit_limit} — see bot/handlers/delegate_admin.py's /delegate_cap —
    leaves every other field on the existing row untouched. Do not rely on
    "the field has a default" to mean "omitting it is safe" on an update;
    it is safe only because the router checks presence, not value."""
    customer_id: Optional[int] = None
    group_id: Optional[int] = None
    telegram_id: int
    label: Optional[str] = Field(default=None, max_length=100)
    # allow_inf_nan=False: float("inf") passes a plain ge=0 check (inf >= 0
    # is True) and would silently mean "no limit" while looking like a real
    # bounded number everywhere it's displayed.
    credit_limit: Optional[float] = Field(default=None, ge=0, le=1_000_000_000, allow_inf_nan=False)
    daily_create_cap: int = Field(default=20, ge=1, le=500)
    username_prefix: str = Field(default="d", min_length=1, max_length=12, pattern=r"^[a-zA-Z0-9_]+$")
    default_duration_days: int = Field(default=30, ge=1, le=3650)


class DelegateRead(BaseModel):
    id: int
    customer_id: Optional[int]
    group_id: Optional[int]
    scope_name: str
    # Optional since invite links: None on a PENDING invite row no Telegram
    # account has claimed yet (see models.Delegate's docstring).
    telegram_id: Optional[int]
    label: Optional[str]
    is_active: bool
    credit_limit: Optional[float]
    daily_create_cap: int
    username_prefix: str
    default_duration_days: int
    created_at: datetime
    # Only meaningful on a PENDING invite row: when the deep link stops
    # working, and the deep link itself (None on claimed rows — an already
    # claimed grant has no link to hand out).
    claim_expires_at: Optional[datetime] = None
    invite_url: Optional[str] = None


class DelegateInviteCreateRequest(BaseModel):
    """Operator-only (POST /api/delegate/invite). Exactly one of
    customer_id/group_id — same XOR rule as DelegateCreateRequest, enforced
    in the router so the 400 can name the rule instead of a generic
    pydantic validation error."""
    customer_id: Optional[int] = None
    group_id: Optional[int] = None


class DelegateInviteRead(DelegateRead):
    """Response of POST /api/delegate/invite — the freshly created PENDING
    row plus its ready-to-send deep link. invite_url is non-Optional here:
    a successful invite creation always produced one."""
    invite_url: str


class DelegateClaimRequest(BaseModel):
    """delegate_bot only (POST /api/delegate/bot/claim): bind the tapping
    user's Telegram account to the PENDING invite row the token names."""
    token: str
    telegram_id: int
    telegram_username: Optional[str] = None


class DelegateSessionRequest(BaseModel):
    telegram_id: int


class DelegateSession(BaseModel):
    """Everything delegate_bot needs to draw its menu for one delegate, in
    one call — same reasoning as ShopBotSession: splitting this into several
    round-trips would make one tap depend on all of them succeeding."""
    delegate_id: int
    label: Optional[str]
    scope_name: str  # the customer's or group's display name, for the menu header
    default_duration_days: int
    # Quick-pick GB presets shown as buttons — mirrors the shop bot's
    # QUICK_VOLUMES, purely a UI convenience computed server-side so the
    # bot doesn't hardcode a list that can drift from what's sane for this
    # delegate's own typical package sizes.
    quick_volumes_gb: list[int]


class DelegateAccountRow(BaseModel):
    id: int
    marzban_username: str
    used_traffic: int
    data_limit: Optional[int]
    expire: Optional[int]
    status: Optional[str]
    subscription_url: Optional[str]
    created_at: datetime


class DelegateAccountCreateRequest(BaseModel):
    telegram_id: int
    data_limit_gb: float = Field(gt=0, le=10240)


class DelegateAccountRenewRequest(BaseModel):
    telegram_id: int
    extend_gb: float = Field(gt=0, le=10240)
    # None = the delegate's own default_duration_days (the common case —
    # renewing is "give it more of the usual"); explicit only if a future
    # UI ever wants to offer a different length.
    extend_days: Optional[int] = Field(default=None, gt=0, le=3650)


class DelegateAccountDeleteRequest(BaseModel):
    telegram_id: int


# ---- server monitoring (see scripts/monitor/README.md for the architecture) ----
# Body of POST /api/monitor/ingest, sent once a minute by each server's agent.
# Everything numeric is optional-with-default so an agent on a minimal box
# (no conntrack, no swap, ...) can still report what it has — a missing metric
# reads as 0/empty downstream, never as a rejected payload.

class MonitorMetricIn(BaseModel):
    ts: datetime
    uptime_s: int = 0
    load1: float = 0.0
    load5: float = 0.0
    load15: float = 0.0
    cpu_cores: int = 0
    cpu_pct: float = 0.0
    steal_pct: float = 0.0
    mem_total_mb: int = 0
    mem_used_mb: int = 0
    mem_avail_mb: int = 0
    swap_used_mb: int = 0
    disk_used_pct: float = 0.0
    net_rx_bps: float = 0.0
    net_tx_bps: float = 0.0
    net_err_delta: int = 0
    net_drop_delta: int = 0
    conntrack_count: int = 0
    conntrack_max: int = 0
    tcp_retrans_pct: float = 0.0
    extra: dict[str, Any] = Field(default_factory=dict)


class MonitorEventIn(BaseModel):
    ts: datetime
    type: str = Field(max_length=64)
    severity: Literal["info", "warn", "critical"] = "info"
    detail: str = Field(default="", max_length=2000)


class MonitorIngestIn(BaseModel):
    server_id: str = Field(max_length=64)
    metrics: Optional[MonitorMetricIn] = None
    events: list[MonitorEventIn] = Field(default_factory=list, max_length=100)


# ---- Charge history (read-only) -------------------------------------------
# Shapes for GET /api/history/charges — a windowed HISTORY of what happened,
# not a balance. Every money figure below is summed directly from the ledger
# rows inside the selected window (the endpoint never calls MoneyBook, whose
# sums answer "what does this entity owe right now" at account/group/customer
# scope — a different question with different row-selection rules, e.g.
# group-level entries roll up there but never appear per-account here).


class HistoryAccount(BaseModel):
    """A selected account as the history view needs it — emitted for EVERY
    requested id, even ones with zero rows in the window (the chart shows
    them as an empty lane with "no charges in this period", they don't
    silently vanish)."""

    id: int
    username: str
    status: Optional[str] = None
    deleted: bool = False
    customer_id: Optional[int] = None
    customer_name: Optional[str] = None
    group_id: Optional[int] = None
    group_name: Optional[str] = None
    # The raw persisted field, NOT the effective mode (a grouped account
    # bills as its group's mode — see schemas.AccountRow.effective_billing_mode
    # for where that distinction matters). History reports what was stored;
    # it makes no billing decision.
    billing_mode: BillingMode


class HistoryEntry(BaseModel):
    """One ledger row inside the window. `date` is serialized with a UTC
    marker — the column is stored naive-UTC, so attaching UTC here states the
    truth the column always had."""

    id: int
    account_id: int
    date: datetime
    type: LedgerType
    amount: float
    # NULL = unknown ("—", never 0) — charges predating GB tracking or manual
    # money-only entries. See LedgerEntry.gb_amount.
    gb_amount: Optional[float] = None
    consumed_gb: Optional[float] = None
    source: LedgerSource
    created_by: Optional[str] = None
    note: Optional[str] = None
    # True = the operator voided this row (a mistaken deposit/charge): shown
    # struck through, excluded from every summary/totals figure.
    voided: bool = False
    void_reason: Optional[str] = None


class HistoryPackage(BaseModel):
    """A structured "package became active" event (QueuedPlan with
    status='activated') — the only structured record of volume being added.
    pending/cancelled plans are deliberately excluded: they never changed
    the account."""

    account_id: int
    activated_at: datetime
    data_limit_gb: float
    duration_days: int


class HistoryMarker(BaseModel):
    """A non-money AccountEvent shown as a tick on the timeline. `detail` is
    free text for the tooltip ONLY — it is never parsed for numbers."""

    account_id: int
    date: datetime
    action: str
    detail: str


class HistorySummary(BaseModel):
    """Per-account (or selection-wide) aggregates over the window's rows.
    charged_gb_known sums ONLY rows with a non-NULL gb_amount and is None when
    no charge in the window carries one — NULL is never flattened to 0; pair
    it with charged_gb_known_count to state honestly how many charges
    contributed (e.g. "20 GB recorded on 3 of 7 charges")."""

    charge_count: int
    charged_amount: float
    charged_gb_known: Optional[float] = None
    charged_gb_known_count: int = 0
    credit_count: int = 0
    # None when credit_count == 0 (no credit row to display) — mirrors
    # BalanceRead.credited_amount's "None = displayed as —" convention.
    credited_amount: Optional[float] = None
    first_charge_at: Optional[datetime] = None
    last_charge_at: Optional[datetime] = None
    # Mean gap between consecutive charges in days; needs >= 2 charges to
    # mean anything, hence None otherwise.
    avg_days_between_charges: Optional[float] = None


class ChargeHistoryResponse(BaseModel):
    accounts: list[HistoryAccount]
    entries: list[HistoryEntry]
    packages: list[HistoryPackage]
    markers: list[HistoryMarker]
    # Keyed by str(account_id) — JSON object keys are strings.
    summaries: dict[str, HistorySummary]
    totals: HistorySummary


# ══════════════════════════════════════════════ telegram connections (2026-10-24)
#
# One operator view over "who is reachable through Telegram and what they did
# there" — the shop-bot link, the delegate grant, and the merged bot timeline.
# See routers/connections.py for the assembly rules; every field here is a
# read of rows other flows already wrote.

class ShopLinkSummary(BaseModel):
    """The shop-bot link of one customer, collapsed to the state its row is in:
    "linked" (owner pressed Start — carries the telegram identity + wallet),
    "pending" (a one-time invite link exists, unclaimed), "none"."""

    state: Literal["linked", "pending", "none"]
    invite_url: Optional[str] = None
    claim_expires_at: Optional[datetime] = None
    linked_at: Optional[datetime] = None
    shop_user_id: Optional[int] = None
    telegram_id: Optional[int] = None
    telegram_username: Optional[str] = None
    display_name: Optional[str] = None
    wallet_balance: Optional[int] = None
    last_seen_at: Optional[datetime] = None
    is_blocked: bool = False
    # Pending bind-by-identity claim — the operator typed a @username/name
    # and is waiting for the customer's first bot message.
    bind_claim_username: Optional[str] = None
    bind_claim_display_name: Optional[str] = None
    bind_claim_created_at: Optional[datetime] = None


class DelegateSummary(BaseModel):
    """The customer-scoped delegate grant, collapsed to the one row that
    matters (active claim > pending invite > most recent revoked)."""

    id: int
    state: Literal["claimed", "pending", "revoked"]
    telegram_id: Optional[int] = None
    label: Optional[str] = None
    credit_limit: Optional[float] = None
    claim_expires_at: Optional[datetime] = None
    is_active: bool = True


class ConnectionRow(BaseModel):
    """One row of GET /api/connections — a customer with both of their
    telegram touchpoints side by side."""

    customer_id: int
    name: str
    kind: str  # "individual" | "family"
    contact: Optional[str] = None
    accounts_count: int = 0
    shop: ShopLinkSummary
    delegate: Optional[DelegateSummary] = None


class BotHistoryItem(BaseModel):
    """One merged-timeline row of GET /api/connections/{id}/bot-history.
    `amount` is whole-Toman for shop kinds (signed: purchase debits) and
    Toman for ledger rows; None where the kind has no money figure."""

    ts: datetime
    kind: Literal["order", "topup", "wallet", "account_event", "ledger"]
    title: str
    detail: Optional[str] = None
    amount: Optional[float] = None
    account_username: Optional[str] = None

