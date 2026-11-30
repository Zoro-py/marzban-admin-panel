export type AccountRole = 'primary' | 'sub'
export type LedgerType = 'charge' | 'credit'
export type LedgerSource = 'web' | 'bot' | 'sync' | 'delegate'
export type BillingMode = 'prepay' | 'payg'

export interface Customer {
  id: number
  name: string
  contact: string | null
  is_group_rep: boolean
  // Label only: 'family' = one payer owning several accounts. No money math reads it.
  kind: 'individual' | 'family'
  created_at: string
  // Set when the customer was removed from the lists (soft delete); history is kept.
  archived_at?: string | null
}

export interface CustomerWithBalance extends Customer {
  // POSTED only — roll-up of the accounts they own plus the groups they
  // represent. Prefer net_owed for display.
  balance: number
  // What they owe right now, including usage not yet invoiced.
  net_owed: number
  account_count: number
  // Groups this customer is the billing representative for (computed
  // server-side from Group rows, not the manual is_group_rep flag).
  represented_group_names: string[]
  // Present only when the list was fetched with ?since= (the list pages'
  // date-picker): posted-in-window, and net = posted-since + current pending
  // (pending is window-blind by nature — same semantics as Balance-since).
  balance_since?: number | null
  net_owed_since?: number | null
}

export interface Group {
  id: number
  name: string
  representative_customer_id: number
  billing_cycle_days: number
  rate_per_gb: number | null
  billing_mode: BillingMode
  last_settled_at: string | null
  created_at: string
}

export interface GroupWithBalance extends Group {
  // POSTED only — roll-up of this group's members plus any group-level entry
  // not tied to one member. Prefer net_owed for display.
  balance: number
  // balance + pending_amount: what the group owes right now, and exactly the
  // sum of its members' own net_owed — guaranteed to reconcile with the
  // member rows shown underneath it.
  net_owed: number
  account_count: number
  // Marzban's own used_traffic counter, summed — NOT what drives billing.
  total_used_traffic: number
  // Usage accrued since the group's last settlement — what a settle right
  // now would actually charge. This is the figure to show as "current usage."
  current_cycle_used_bytes: number
  // What settling right now would charge, at each member's effective rate.
  pending_amount: number
  next_due_at: string
  is_due: boolean
  // Window variants — see CustomerWithBalance above.
  balance_since?: number | null
  net_owed_since?: number | null
}

export interface Account {
  id: number
  marzban_username: string
  customer_id: number | null
  group_id: number | null
  role: AccountRole
  rate_per_gb: number | null
  billing_mode: BillingMode
  used_traffic: number
  lifetime_used_traffic: number
  data_limit: number | null
  expire: number | null
  status: string | null
  // Marzban's own subscription link for this user — relative ("/sub/<token>")
  // or absolute depending on the panel's config. The backend already resolves
  // it to something openable before sending it here.
  subscription_url: string | null
  last_synced_at: string | null
  // Opt-out — gates the near-quota/near-expiry auto-renew queue only.
  // Defaults true; explicit false is how an operator excludes a specific
  // account (or a whole bulk-created batch) from ever being auto-renewed.
  auto_renew_enabled: boolean
  created_at: string
  // Set = ledger reconciled against Marzban's real usage (operator stamp).
  accounting_synced_at: string | null
  // The customer's own nickname for this service (set via the shop bot).
  service_name: string | null
}

// ---- bulk ("family") account creation ----

export interface BulkAccountPlannedName {
  index: number
  marzban_username: string
  already_exists: boolean
}

export interface BulkAccountPreview {
  base_name: string
  start_index: number
  names: BulkAccountPlannedName[]
  will_create: number
  will_skip: number
}

export type BulkAccountItemStatus = 'created' | 'skipped_exists' | 'created_untracked' | 'failed'

export interface BulkAccountItem {
  marzban_username: string
  status: BulkAccountItemStatus
  account_id: number | null
  subscription_url: string | null
  error: string | null
}

export interface BulkAccountResult {
  base_name: string
  start_index: number
  requested: number
  created: number
  skipped: number
  failed: number
  items: BulkAccountItem[]
  notifications_queued: boolean
  aborted_reason: string | null
  // Who the batch was attached to (given, or the default family customer).
  customer_id: number | null
  customer_name: string | null
  // Things to act on even though the batch "succeeded" (e.g. unowned accounts).
  warnings?: string[]
}

export interface BulkAccountRequest {
  base_name: string
  count: number
  start_index?: number | null
  customer_id?: number | null
  group_id?: number | null
  // With no customer and no group the backend attaches the batch to ONE family
  // customer named after the base; true opts out (test/one-off accounts).
  unassigned?: boolean
  rate_per_gb?: number | null
  expire_days?: number | null
  data_limit_gb?: number | null
  note?: string | null
  notify?: boolean
  // Applied to every account in the batch. Default true (today's behavior).
  auto_renew_enabled?: boolean
  // One account with EXACTLY base_name (count must be 1), no numeric suffix.
  exact_name?: boolean
  // payg is created in payg's standard shape (no expiry, 300 GiB cap); days/GB are ignored.
  billing_mode?: BillingMode
}

export type UsageConfidence = 'insufficient_data' | 'preliminary' | 'full'

export interface AccountRow extends Account {
  customer_name: string | null
  group_name: string | null
  // Where this account came from: "web" (operator, detail = their login),
  // "bulk" (family batch), "shop" (shop bot, detail = order ref), "delegate"
  // (delegate self-service), "sync" (adopted from Marzban). null = unknown.
  created_via?: 'web' | 'bulk' | 'shop' | 'delegate' | 'sync' | null
  created_via_detail?: string | null
  effective_rate: number
  // Whether effective_rate came from an actual configured value somewhere in
  // the chain, vs. falling through to 0 because nothing was ever set — an
  // explicit 0 (comp/free account) is rate_configured=true, distinct from
  // never-configured.
  rate_configured: boolean
  // POSTED ledger entries only — prefer net_owed for display.
  payer_balance: number
  // Unbilled amount since the last settle (not yet a real ledger charge).
  pending_amount: number
  // Window variants for the list pages' date-picker — see CustomerWithBalance.
  payer_balance_since?: number | null
  net_owed_since?: number | null
  // THE figure to show as "what do they owe": payer_balance + pending_amount.
  // Posted debt and not-yet-invoiced usage are the same debt at two stages,
  // so showing them as two competing numbers made someone who had just paid
  // look like they still owed the full unbilled amount.
  net_owed: number
  // How this account is ACTUALLY billed: its group's mode when grouped
  // (group settle bills every member by the group's mode regardless of their
  // own field), else its own billing_mode. Use this, not the raw
  // `billing_mode` field, for anything deciding "is this payg."
  effective_billing_mode: BillingMode
  monthly_avg_usage_gb: number | null
  usage_confidence: UsageConfidence
  usage_sample_days: number
  // True if a queued next plan is waiting to activate when this plan ends.
  has_next_plan: boolean
}

export interface NextPlan {
  id: number
  account_id: number
  data_limit_gb: number
  duration_days: number
  // null = keeps whatever billing_mode the account has at activation time.
  billing_mode: BillingMode | null
  status: 'pending' | 'activated' | 'cancelled'
  created_at: string
  activated_at: string | null
}

export interface AccountInvoice {
  account_id: number
  since: string | null
  billable_gb: number
  rate_per_gb: number
  amount: number
}

export interface RateChange {
  id: number
  scope: 'account' | 'group' | 'default'
  account_id: number | null
  group_id: number | null
  // null = "unset" (inherited via the effective-rate chain), never zero.
  old_rate: number | null
  new_rate: number | null
  created_by: string | null
  created_at: string
}

export interface LedgerEntry {
  id: number
  type: LedgerType
  amount: number
  date: string
  customer_id: number | null
  group_id: number | null
  account_id: number | null
  note: string | null
  source: LedgerSource
  // Raw login username of the operator — web-sourced rows only.
  created_by: string | null
  // GB the charge bills for (null = unknown/never recorded — never 0).
  // The backend always sent these; the frontend type simply never had them.
  gb_amount: number | null
  consumed_gb: number | null
  consumed_amount: number | null
  // Void stamp (2026-10-24): a withdrawn mistaken entry. Excluded from every
  // balance/sum; still listed, struck through, with who/when/why.
  voided_at: string | null
  voided_by: string | null
  void_reason: string | null
}

export interface Balance {
  entity_type: 'customer' | 'group' | 'account'
  entity_id: number
  total_charge: number
  total_credit: number
  balance: number
  // GB billed (sold) and GB of actual usage attributed to charges within the
  // same window/scope. null = no known-GB charge in the window (entries
  // predating GB tracking / manual money-only rows) — shown as "—", never 0.
  gb_charged: number | null
  gb_consumed: number | null
  // Toman equivalents for the two figures above: gross charges in the
  // window, and the consumed GB valued at each charge's own rate (an
  // estimate of what the consumed data was worth, NOT what they owe).
  charged_amount: number | null
  consumed_amount: number | null
  // Gross credit (payment) amounts in the same window/scope. null = no
  // credit row in the window — shown as "—", never 0. Pairs with
  // charged_amount so a settle+payment pair reads as charged AND credited.
  credited_amount: number | null
  // Live open-cycle usage no charge has attributed yet (like the money
  // "pending" figure, deliberately unaffected by the since date).
  gb_pending: number | null
  // The money sibling of gb_pending — accrued usage not yet invoiced at the
  // current rate, same window-blind semantics. Shown as the accruing tag's
  // Toman equivalent so the widget states posted AND accruing together.
  pending_amount: number | null
  // Headline: balance (posted in the window) + pending_amount (not invoiced
  // yet). Null only from an older backend — fall back to `balance`.
  net_owed?: number | null
  // Billable GB not yet invoiced (whole unbilled package for prepay, metered
  // usage for payg) — the GB sibling of pending_amount. Not gb_pending.
  pending_gb?: number | null
  // Charges in the window, how many carry a GB figure, and the money of those.
  charge_count?: number | null
  charge_count_with_gb?: number | null
  charged_amount_gb_known?: number | null
  // The scope's real posted balance right now, window-blind (same as this
  // endpoint with no `since`). Equal to `balance` when `since` was not
  // provided. See `carried_over_balance` for why this exists.
  all_time_balance?: number | null
  // all_time_balance - balance: what was already posted before `since` —
  // nonzero means a charge or credit inside the window is actually settling
  // something from outside it, which can make `balance`/`net_owed` swing
  // the "wrong" way for a window that starts mid-cycle.
  carried_over_balance?: number | null
}

/** GET /api/ledger/statement — see backend/app/statement.py. */
export interface StatementEntry {
  id: number
  date: string
  type: 'charge' | 'credit'
  amount: number
  gb_amount: number | null
  consumed_gb: number | null
  note: string | null
  account: string | null
  source: string | null
  created_by: string | null
  balance_after: number
}

export type RechargeKind = 'package' | 'panel' | 'delegate' | 'outside_panel'

export interface StatementRecharge {
  date: string
  account_id: number
  account: string
  kind: RechargeKind
  gb: number
  days?: number
  counted: boolean
}

export type UsageStatus = 'complete' | 'estimated' | 'partial' | 'unavailable' | 'skipped'

export interface Statement {
  scope: { type: 'account' | 'group' | 'customer'; id: number; name: string; account_count: number; billing_modes: string[] }
  window: { since: string; until: string; is_open: boolean }
  statement: {
    opening_balance: number
    charged: number
    charge_count: number
    paid: number
    payment_count: number
    closing_balance: number
    pending: number
    pending_gb: number
    owed_now: number
    all_time_posted: number
  }
  charges_gb: { gb: number | null; with_gb: number; of: number }
  volume: {
    recharged_gb: number
    recharge_count: number
    by_kind: Record<RechargeKind, { gb: number; count: number }>
    excluded: StatementRecharge[]
    used_gb: number | null
    used_estimated_gb: number
    usage_status: UsageStatus
    usage_errors: string[]
    utilization_pct: number | null
    toman_per_used_gb: number | null
  }
  months: {
    month: string
    start: string
    end: string
    charged: number
    charge_count: number
    paid: number
    payment_count: number
    recharged_gb: number
    recharge_count: number
    used_gb: number | null
    used_estimated_gb: number
  }[]
  accounts: {
    account_id: number
    username: string
    billing_mode: string
    rate: number
    deleted: boolean
    charged: number
    charge_count: number
    paid: number
    recharged_gb: number
    recharge_count: number
    used_gb: number | null
    used_estimated_gb: number
    /** What this account would have been charged on PAYG for its actual
     * usage, at its own rate. Only set for a live prepay account whose usage
     * over the window is known; null otherwise (never a silent 0). */
    payg_equivalent: number | null
    pending: number
  }[]
  /** Prepay accounts only: what they were actually charged in this window
   * vs. what their actual usage would have cost on PAYG, at each account's
   * own rate. Null when no live prepay account's usage is known. */
  prepay_vs_payg: {
    prepay_charged: number
    payg_equivalent: number | null
    diff: number | null
    accounts_missing_usage: number
  } | null
  /** One row per Marzban usage period (between two usage resets) that
   * overlaps the window: exact usage of that period, the package sold for it
   * (when matched), and what was billed for it. */
  periods: {
    account_id: number
    account: string
    start: string
    end: string | null
    is_open: boolean
    mode: string
    used_gb: number
    package_gb: number | null
    used_pct: number | null
    billed: number | null
    billed_gb: number | null
    pending: number | null
    partial_in_window: boolean
  }[]
  recharges: StatementRecharge[]
  entries: StatementEntry[]
  entries_truncated: boolean
  last_payment_at: string | null
}

export interface InvoiceLine {
  account_id: number
  marzban_username: string
  billable_gb: number
  rate_per_gb: number
  amount: number
}

export interface GroupInvoice {
  group_id: number
  rate_per_gb: number
  cycle_started_at: string | null
  lines: InvoiceLine[]
  total_amount: number
}

export interface ReportSummary {
  overdue_customers: { customer_id: number; name: string; balance: number; kind?: 'individual' | 'family' }[]
  // has_next_plan: whether a next plan is already queued for this account —
  // shown alongside these four buckets specifically so the operator can tell
  // what still needs a decision from what's already covered.
  exhausted_accounts: { account_id: number; marzban_username: string; used_pct: number; owner_name: string | null; has_next_plan: boolean }[]
  near_quota_accounts: { account_id: number; marzban_username: string; used_pct: number; owner_name: string | null; has_next_plan: boolean }[]
  expired_accounts: { account_id: number; marzban_username: string; days_left: number; owner_name: string | null; has_next_plan: boolean }[]
  near_expiry_accounts: { account_id: number; marzban_username: string; days_left: number; owner_name: string | null; has_next_plan: boolean }[]
  no_rate_accounts: { account_id: number; marzban_username: string; owner_name: string | null }[]
  unassigned_accounts: { account_id: number; marzban_username: string; balance: number }[]
  pending_settlement: {
    type: 'group' | 'account'
    id: number
    name: string
    billing_mode: BillingMode
    // Unbilled amount since the last settle (not yet a real ledger charge).
    pending_amount: number
    // Real posted debt (charges minus credits) for this entity.
    balance: number
    // balance + pending_amount — what they actually owe right now, and the
    // figure this queue is sorted by.
    net_owed: number
    is_due: boolean | null
    days_overdue: number | null
  }[]
  total_pending: number
  total_accounts: number
  total_customers: number
  // C12 notify heartbeat (D16): when the operator notify channel last had a
  // successful send. null/missing = never succeeded — a real alarm state, not
  // "0 minutes ago". Dashboard shows all three states (never / stale / ok).
  last_notify_success_at?: string | null
  notify_heartbeat_minutes_ago?: number | null
}

export interface AccountEvent {
  id: number
  account_id: number
  action: string
  detail: string
  date: string
  source: LedgerSource
  // Raw login username of the operator — web-sourced events only.
  created_by: string | null
}

export interface SyncStatus {
  last_synced_at: string | null
  account_count: number
}

export type OnlineHistoryRange = '1d' | '3d' | '1w' | '1m'

export interface OnlineHistoryPoint {
  recorded_at: string
  online_count: number
  total_accounts: number
}

export interface OnlineHistory {
  range: OnlineHistoryRange
  points: OnlineHistoryPoint[]
}

export interface SystemStatus {
  cpu_percent: number
  mem_percent: number
  mem_used_mb: number
  mem_total_mb: number
  // POSIX-only server-side (null on Windows dev, never faked as 0).
  load_avg_1m: number | null
}

export interface UpcomingRenewal {
  queued_plan_id: number
  account_id: number
  marzban_username: string
  owner_name: string | null
  data_limit_gb: number
  duration_days: number
  // gb * effective_rate at read time — an estimate, not a locked-in price;
  // the real charge is computed fresh again at activation.
  estimated_amount: number
  rate_per_gb: number
  // Null if the account has no expire set (shouldn't normally happen for a
  // queued plan, but not assumed).
  days_until_activation: number | null
  queued_at: string
}

export type AnomalyKind = 'rate_mismatch' | 'external_change_unbilled' | 'stale_open_period' | 'dampened_resize'

export interface Anomaly {
  kind: AnomalyKind
  account_id: number
  account: string
  date: string
  entry_id?: number
  // Shape depends on `kind` — see backend/app/audit.py's docstring for each
  // one's exact fields; read defensively (optional chaining / fallbacks)
  // rather than asserting a shape per kind here.
  detail: Record<string, unknown>
}

export interface AnomaliesReport {
  scanned_accounts: number
  window: { since: string; until: string; days: number }
  usage_log_available: boolean
  usage_log_error: string | null
  counts: Record<AnomalyKind, number>
  findings: Anomaly[]
}

export interface FinanceTransaction {
  id: number
  type: LedgerType
  amount: number
  date: string
  note: string | null
  customer_name: string | null
  group_name: string | null
  // Void flag (2026-10-24): shown struck through; excluded from money figures.
  voided?: boolean
  void_reason?: string | null
}

export interface RateOverviewRow {
  account_id: number
  marzban_username: string
  customer_name: string | null
  group_name: string | null
  rate_per_gb: number
  rate_configured: boolean
  billing_mode: BillingMode
  effective_rate_source: 'account' | 'group' | 'default'
}

export interface FinanceSummary {
  total_outstanding: number
  total_credit_balance: number
  revenue_this_month: number
  charged_this_month: number
  revenue_by_day: { date: string; amount: number }[]
  charged_by_day: { date: string; amount: number }[]
  recent_transactions: FinanceTransaction[]
  rate_overview: RateOverviewRow[]
}

export interface MonthlySettlementBatch {
  id: number
  jalali_period: string
  group_id: number | null
  account_id: number | null
  // Snapshot at settle time — a later rename doesn't rewrite history.
  display_name: string
  billable_gb: number
  amount: number
  settled_at: string
  marked_paid_at: string | null
}

export interface MonthlySettlementRunResult {
  ran: boolean
  reason?: string
  period?: string
  groups?: number
  accounts?: number
  settled?: number
  failed?: number
  total?: number
}

// ---- self-serve shop ----
// Every amount below is WHOLE TOMAN as a number with no decimal part — the
// backend stores these as int for a reason (see the shop section header in
// backend/app/models.py). Never format them with decimals; never divide one.

export interface ShopIssueOrder {
  id: number
  customer: string
  telegram_id: number | null
  price: number
  data_limit_gb: number
  error: string | null
  created_at: string
}

export interface ShopIssues {
  stuck: ShopIssueOrder[]
  failed: ShopIssueOrder[]
  counts: { stuck: number; failed: number }
}

export interface ShopSettings {
  id: number
  is_open: boolean
  price_per_gb: number
  min_gb: number
  max_gb: number
  plan_duration_days: number
  card_number: string | null
  card_holder: string | null
  username_prefix: string
  min_topup: number
  max_topup: number
  shop_name: string | null
  support_handle: string | null
  approval_eta_minutes: number
  provisional_enabled: boolean
  provisional_gb: number
  provisional_hours: number
  trial_enabled: boolean
  trial_gb: number
  trial_hours: number
  payg_enabled: boolean
  payg_rate_per_gb: number | null
  // Marzban inbound tags applied to accounts the SHOP creates (purchases and
  // payg starts). Empty/undefined = Marzban's own panel defaults. The panel
  // picks them from the server's LIVE inbounds (shopApi.shopInbounds).
  shop_inbound_tags?: string[] | null
}

// One entry of GET /api/shop/inbounds — the server's LIVE inbounds grouped by
// tag, so the operator only ever selects tags that actually exist.
export interface ShopInboundInfo {
  tag: string
  protocol: string
  hosts: string[]
  selected: boolean
}

export interface ShopInboundsResponse {
  inbounds: ShopInboundInfo[]
  selected: string[]
}

export interface ShopUser {
  id: number
  telegram_id: number
  telegram_username: string | null
  display_name: string | null
  phone: string | null
  customer_id: number | null
  is_blocked: boolean
  balance: number
  created_at: string
  last_seen_at: string | null
}

export type ShopWalletEntryType = 'topup' | 'purchase' | 'refund' | 'adjust'

export interface ShopWalletEntry {
  id: number
  shop_user_id: number
  type: ShopWalletEntryType
  amount: number // signed
  note: string | null
  topup_id: number | null
  order_id: number | null
  created_at: string
}

export type ShopTopupStatus = 'pending' | 'approved' | 'rejected'

export interface ShopTopup {
  id: number
  shop_user_id: number
  claimed_amount: number
  approved_amount: number | null
  receipt_file_id: string | null
  // Alternative to receipt_file_id (never both) — a typed tracking code
  // instead of a photo.
  receipt_text: string | null
  // True = the customer designated this payment «پرداخت بدهی صورت‌حساب»:
  // approving posts a LEDGER credit; the wallet is untouched.
  for_debt?: boolean
  status: ShopTopupStatus
  reject_reason: string | null
  created_at: string
  reviewed_at: string | null
  // The code the customer was given and will quote back to you.
  reference_code: string | null
  // Set when this payment was sent FOR a plan — approving it delivers that
  // plan too, so an under-approval leaves the customer waiting.
  order_id: number | null
  telegram_id: number | null
  display_name: string | null
}

// awaiting_payment: chosen, nothing paid, nothing held — safe to ignore.
export type ShopOrderStatus = 'awaiting_payment' | 'provisioning' | 'delivered' | 'failed'

export interface ShopOrder {
  id: number
  shop_user_id: number
  data_limit_gb: number
  duration_days: number
  price: number
  status: ShopOrderStatus
  account_id: number | null
  marzban_username: string | null
  error: string | null
  created_at: string
  delivered_at: string | null
  is_provisional: boolean
  telegram_id: number | null
  display_name: string | null
}

// ---- shop-bot link for an existing customer (GET /api/shop/link/{id}) ----
// Mirrors schemas.ShopLinkState exactly. The customer-side of binding a
// hand-created customer to the shop bot (models.Customer.shop_user_id):
// 'not_linked' → nothing on the row; 'pending' → a one-time invite exists
// (invite_url/claim_expires_at populated); 'linked' → claimed, the customer's
// accounts show in the bot's «سرویس‌های من» and purchases renew in place.
export type ShopLinkStatus = 'not_linked' | 'pending' | 'linked'

export interface ShopLinkState {
  customer_id: number
  customer_name: string
  status: ShopLinkStatus
  // Only on a pending invite — a claimed link is a dead link (the token is
  // cleared on claim), same rule as DelegateRead.invite_url.
  invite_url: string | null
  claim_expires_at: string | null
  linked_telegram_id: number | null
  linked_at: string | null
  // How many of the customer's accounts the bot now shows (live accounts —
  // deleted-from-Marzban ones are excluded server-side).
  accounts_linked: number
  // Pending bind-by-identity claim (2026-10-24): the operator typed a
  // @username/name without a numeric id; the customer's first bot message
  // completes the bind. NULL = no pending claim.
  bind_claim_username: string | null
  bind_claim_display_name: string | null
  bind_claim_created_at: string | null
  // Payg customers: the person who wrote to the bot under the claimed
  // identity (id from their own message) - waits for the operator's confirm.
  bind_claim_arrived_telegram_id: number | null
  bind_claim_arrived_name: string | null
  bind_claim_arrived_username: string | null

  // Payg preview: standalone payg accounts can be converted+linked in one
  // click (what the conversion will charge, approximately); payg coming from
  // groups is not convertible here (flip the group first).
  has_payg: boolean
  payg_pending_amount: number
  payg_group_names: string[]
  // The customer's whole debt now (posted + not yet invoiced).
  owed_now: number
  linked_telegram_username: string | null
  linked_display_name: string | null
  also_linked_customers: string[]
}

// Response of POST /api/shop/link-invite (mirrors schemas.ShopLinkInviteRead —
// the minted deep link plus whose row it binds).
export interface ShopLinkInvite {
  customer_id: number
  customer_name: string
  invite_url: string
  claim_expires_at: string
}

// Response of POST /api/shop/link/{id}/telegram (mirrors
// schemas.ShopTelegramBindResult): the operator's direct bind. A false
// notification_delivered is NOT an error — Telegram refuses bot-initiated
// contact until the customer has pressed /start once; the binding itself
// works either way and the reason rides in notification_note.
export interface ShopTelegramBindResult {
  customer_id: number
  customer_name: string
  linked_telegram_id: number
  accounts_linked: number
  notification_delivered: boolean
  notification_note: string | null
  // The one-click conversion report (convert_payg): how many standalone payg
  // accounts were settled+flipped to prepay, and the total charge posted.
  converted_payg_accounts?: number
  settled_amount?: number
}

// ---- delegates (operator-granted self-service via delegate_bot) ----
// Mirrors schemas.DelegateRead: exactly one of customer_id/group_id is set —
// the delegate's scope. See backend models.Delegate for the trust-boundary
// reasoning behind what a grant actually allows.
// Two lifecycle states (models.Delegate docstring): PENDING INVITE —
// telegram_id null, is_active false, waiting for the customer to open the
// one-time invite link; CLAIMED — telegram_id set, is_active true, the
// customer's Telegram account is bound and the bot session works.
export interface Delegate {
  id: number
  customer_id: number | null
  group_id: number | null
  scope_name: string
  telegram_id: number | null
  label: string | null
  is_active: boolean
  credit_limit: number | null
  daily_create_cap: number
  username_prefix: string
  default_duration_days: number
  created_at: string
  // Only meaningful on a PENDING invite row: when the deep link stops
  // working, and the deep link itself (null on claimed rows — the token is
  // cleared once claimed, there is no link left to hand out).
  claim_expires_at: string | null
  invite_url: string | null
}

// Response of POST /api/delegate/invite (mirrors schemas.DelegateInviteRead —
// DelegateRead with invite_url narrowed to non-optional: a successful mint
// always produced a ready-to-send deep link).
export interface DelegateInvite extends Omit<Delegate, 'invite_url'> {
  invite_url: string
}

// Body for POST /api/delegate (partial upsert — see delegatesApi.upsert):
// every field except telegram_id is optional and only written when present.
export interface DelegateUpsert {
  telegram_id: number
  customer_id?: number | null
  group_id?: number | null
  label?: string | null
  credit_limit?: number | null
  daily_create_cap?: number
  username_prefix?: string
  default_duration_days?: number
}

// ---- server monitoring (GET /api/monitor/*, see scripts/monitor/README.md) ----

export interface PingResult {
  loss: number
  avg_ms: number | null
}

export interface MonitorExtra {
  iface?: string
  docker_ok?: boolean
  agent?: string
  ping?: Record<string, PingResult | null>
  containers?: Record<string, string>
}

interface MetricFields {
  ts: string
  server_id: string
  uptime_s: number
  load1: number
  load5: number
  load15: number
  cpu_cores: number
  cpu_pct: number
  steal_pct: number
  mem_total_mb: number
  mem_used_mb: number
  mem_avail_mb: number
  swap_used_mb: number
  disk_used_pct: number
  net_rx_bps: number
  net_tx_bps: number
  net_err_delta: number
  net_drop_delta: number
  conntrack_count: number
  conntrack_max: number
  tcp_retrans_pct: number
}

export type ServerStatus = 'online' | 'stale' | 'unknown'

export interface ServerSummary extends MetricFields {
  extra: MonitorExtra
  status: ServerStatus
  warn_events_24h: number
  last_event: { ts: string; type: string; severity: MonitorSeverity; detail: string } | null
}

export interface ServerMetricPoint extends MetricFields {
  extra: MonitorExtra
}

export type MonitorSeverity = 'info' | 'warn' | 'critical'

export interface MonitorEvent {
  ts: string
  server_id: string
  type: string
  severity: MonitorSeverity
  detail: string
}

// ---- charge history (read-only) ----

export interface HistoryAccount {
  id: number
  username: string
  status: string | null
  deleted: boolean
  customer_id: number | null
  customer_name: string | null
  group_id: number | null
  group_name: string | null
  billing_mode: BillingMode
}

export interface HistoryEntry {
  id: number
  account_id: number
  // ISO UTC — the backend stores naive UTC and stamps +00:00 on the way out.
  date: string
  type: LedgerType
  amount: number
  // null = unknown ("—", never 0) — charges predating GB tracking or manual
  // money-only entries.
  gb_amount: number | null
  consumed_gb: number | null
  source: LedgerSource
  created_by: string | null
  note: string | null
  // True = withdrawn by the operator (struck through; excluded from totals).
  voided?: boolean
  void_reason?: string | null
}

export interface HistoryPackage {
  account_id: number
  activated_at: string
  data_limit_gb: number
  duration_days: number
}

export interface HistoryMarker {
  account_id: number
  date: string
  action: string
  // Free text for display only — never parsed for numbers.
  detail: string
}

export interface HistorySummary {
  charge_count: number
  charged_amount: number
  charged_gb_known: number | null
  charged_gb_known_count: number
  credit_count: number
  credited_amount: number | null
  first_charge_at: string | null
  last_charge_at: string | null
  avg_days_between_charges: number | null
}

export interface ChargeHistory {
  accounts: HistoryAccount[]
  entries: HistoryEntry[]
  packages: HistoryPackage[]
  markers: HistoryMarker[]
  summaries: Record<string, HistorySummary>
  totals: HistorySummary
}

// ════════════════════════════════ telegram connections (2026-10-24) ════════

export interface ShopLinkSummary {
  state: 'linked' | 'pending' | 'none'
  invite_url: string | null
  claim_expires_at: string | null
  linked_at: string | null
  shop_user_id: number | null
  telegram_id: number | null
  telegram_username: string | null
  display_name: string | null
  wallet_balance: number | null
  last_seen_at: string | null
  is_blocked: boolean
  // Pending bind-by-identity claim — the operator typed a @username/name
  // and is waiting for the customer's first bot message.
  bind_claim_username: string | null
  bind_claim_display_name: string | null
  bind_claim_created_at: string | null
}

export interface DelegateSummary {
  id: number
  state: 'claimed' | 'pending' | 'revoked'
  telegram_id: number | null
  label: string | null
  credit_limit: number | null
  claim_expires_at: string | null
  is_active: boolean
}

// One row of GET /api/connections — a customer with both telegram touchpoints
// (shop-bot link + delegate grant) side by side.
export interface ConnectionRow {
  customer_id: number
  name: string
  kind: 'individual' | 'family'
  contact: string | null
  accounts_count: number
  shop: ShopLinkSummary
  delegate: DelegateSummary | null
}

export type BotHistoryKind = 'order' | 'topup' | 'wallet' | 'account_event' | 'ledger'

// One merged-timeline row of GET /api/connections/{id}/bot-history —
// assembled from rows the shop/delegate/operator-bot flows already wrote.
export interface BotHistoryItem {
  ts: string
  kind: BotHistoryKind
  title: string
  detail: string | null
  amount: number | null
  account_username: string | null
}

// Response of POST /api/ledger/{id}/void + /unvoid — the stamped entry plus
// the owning scope's posted balance before/after, so the operator sees what
// the void did to the books in the same response that did it.
export interface LedgerVoidResult {
  entry: LedgerEntry
  scope: 'customer' | 'group' | 'account'
  scope_id: number
  scope_balance_before: number
  scope_balance_after: number
}

// One pending bind-by-identity claim (see ShopLinkState.bind_claim_*).
export interface ShopBindClaimRead {
  id: number
  customer_id: number
  telegram_username: string | null
  display_name: string | null
  created_at: string
  claimed_at: string | null
  claimed_telegram_id: number | null
}
