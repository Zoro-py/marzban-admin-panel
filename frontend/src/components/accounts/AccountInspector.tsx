import * as React from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import {
  ArrowDownCircle,
  ArrowUpCircle,
  CalendarClock,
  CheckCircle2,
  ChevronDown,
  History,
  Layers,
  Link2,
  Receipt,
  RotateCcw,
  Tag,
  Trash2,
  X,
} from 'lucide-react'
import { accountsApi, settingsApi, customersApi, groupsApi, ledgerApi, apiErrorMessage } from '@/lib/api'
import { SettleAccountButton } from '@/components/accounts/SettleAccountButton'
import { LedgerActionDialog } from '@/components/ledger/LedgerActionDialog'
import { BalanceSinceControl } from '@/components/BalanceSinceControl'
import { ChargeHistoryPreview } from '@/components/history/ChargeHistoryPreview'
import type { AccountRow, AccountRole, BillingMode, LedgerSource, LedgerType } from '@/lib/types'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { SearchableSelect } from '@/components/ui/searchable-select'
import { Badge } from '@/components/ui/badge'
import { UsageBar } from '@/components/UsageBar'
import { Money } from '@/components/Money'
import { StatusDot } from '@/components/StatusDot'
import { ShopLinkCard } from '@/components/shop/ShopLinkCard'
import { AccountingSyncBadge } from '@/components/accounts/AccountingSyncBadge'
import { cn, daysUntil, formatAgo, formatDate, formatToman } from '@/lib/utils'

const NONE = '__none__'

/** Opens the account inspector on WHATEVER page you're on by setting the
 * `acct` search param — context (filters, scroll, the page itself) survives,
 * which is the whole point vs. the old navigate-away-and-flash pattern. */
export function useOpenAccountInspector() {
  const [searchParams, setSearchParams] = useSearchParams()
  return React.useCallback(
    (accountId: number) => {
      const next = new URLSearchParams(searchParams)
      next.set('acct', String(accountId))
      setSearchParams(next)
    },
    [searchParams, setSearchParams],
  )
}

/** The single place every per-account action lives: adjust time/data, billing
 * rate & mode, ownership, invoicing, usage reset, and the full history — as
 * inline panel sections instead of five separate modals per table row. */
export function AccountInspector() {
  const [searchParams, setSearchParams] = useSearchParams()
  const acctParam = searchParams.get('acct')
  const accountId = acctParam ? Number(acctParam) : null

  const close = React.useCallback(() => {
    const next = new URLSearchParams(searchParams)
    next.delete('acct')
    setSearchParams(next)
  }, [searchParams, setSearchParams])

  React.useEffect(() => {
    if (accountId === null) return
    function onKey(e: KeyboardEvent) {
      // Radix dialogs (palette, modals) preventDefault their own Escape.
      if (e.key === 'Escape' && !e.defaultPrevented) close()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [accountId, close])

  const accountQuery = useQuery({
    queryKey: ['account', accountId],
    queryFn: () => accountsApi.get(accountId!),
    enabled: accountId !== null,
  })

  if (accountId === null) return null

  return (
    <aside
      className="animate-panel-in fixed inset-y-0 right-0 z-40 flex w-full max-w-[400px] flex-col border-l border-border bg-card shadow-2xl"
      aria-label="Account details"
    >
      {accountQuery.isLoading && (
        <div className="flex h-full items-center justify-center text-xs text-muted-foreground">Loading…</div>
      )}
      {accountQuery.isError && (
        <div className="flex h-full flex-col items-center justify-center gap-3 text-xs text-muted-foreground">
          Couldn't load this account.
          <Button size="sm" variant="outline" onClick={close}>Close</Button>
        </div>
      )}
      {accountQuery.data && <InspectorBody key={accountQuery.data.id} account={accountQuery.data} onClose={close} />}
    </aside>
  )
}

// Where this account came from (see backend enrich_accounts) — the operator's
// «کدوم خودم زدم کدوم باته» answer, in the inspector header.
const ORIGIN_LABEL: Record<string, string> = {
  web: 'وب — خودم',
  bulk: 'وب — دسته',
  shop: 'بات فروش',
  delegate: 'نماینده',
  sync: 'از مرزبان',
}

function InspectorBody({ account, onClose }: { account: AccountRow; onClose: () => void }) {
  const canBill = !!(account.customer_id || account.group_id)
  const days = daysUntil(account.expire)

  return (
    <>
      <header className="flex items-start justify-between gap-2 border-b border-border px-4 py-3">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <StatusDot status={account.status} />
            <h2 className="truncate font-mono text-sm font-semibold">{account.marzban_username}</h2>
            <Badge variant={account.effective_billing_mode === 'payg' ? 'warning' : 'secondary'}>
              {account.effective_billing_mode === 'payg' ? 'pay-as-you-go' : 'prepay'}
            </Badge>
            <AccountingSyncBadge accountId={account.id} username={account.marzban_username} syncedAt={account.accounting_synced_at} />
            {!account.auto_renew_enabled && <Badge variant="outline">auto-renew off</Badge>}
            {account.created_via && (
              <Badge variant="outline" title={account.created_via_detail ?? undefined}>
                {ORIGIN_LABEL[account.created_via] ?? account.created_via}
              </Badge>
            )}
          </div>
          <p className="mt-0.5 truncate text-xs text-muted-foreground">
            {account.customer_id ? (
              <Link className="hover:text-foreground hover:underline" to={`/customers/${account.customer_id}`}>
                {account.customer_name ?? `customer #${account.customer_id}`}
              </Link>
            ) : account.group_id ? null : (
              'unassigned'
            )}
            {account.customer_id && account.group_id ? ' · ' : ''}
            {account.group_id && (
              <Link className="hover:text-foreground hover:underline" to={`/groups/${account.group_id}`}>
                {account.group_name ?? `group #${account.group_id}`}
              </Link>
            )}
          </p>
        </div>
        <Button size="icon-sm" variant="ghost" onClick={onClose} aria-label="Close panel">
          <X />
        </Button>
      </header>

      <div className="flex-1 overflow-y-auto">
        {/* Overview — always visible */}
        <div className="flex flex-col gap-3 border-b border-border px-4 py-3">
          <UsageBar used={account.used_traffic} limit={account.data_limit} />
          <div className="grid grid-cols-2 gap-x-4 gap-y-1.5 text-xs">
            <span className="text-muted-foreground">Expires</span>
            <span
              className={cn(
                'text-right tabular-nums',
                days !== null && days < 0 && 'font-medium text-destructive',
                days !== null && days >= 0 && days <= 3 && 'font-medium text-warning',
              )}
            >
              {account.expire ? `${formatDate(account.expire)} (${days! < 0 ? `${Math.abs(days!)}d ago` : `${days}d`})` : 'never'}
            </span>
            <span className="text-muted-foreground">Monthly average</span>
            <span className="text-right tabular-nums">
              {account.usage_confidence === 'insufficient_data'
                ? 'not enough history'
                : `${account.usage_confidence === 'preliminary' ? '~' : ''}${account.monthly_avg_usage_gb?.toFixed(1)} GB/mo`}
            </span>
            <span className="text-muted-foreground">Rate</span>
            <span className="text-right tabular-nums">
              {!account.rate_configured ? (
                <Badge variant="warning">not set</Badge>
              ) : account.effective_rate > 0 ? (
                `${formatToman(account.effective_rate)}/GB`
              ) : (
                'free'
              )}
            </span>
            {/* ONE figure: posted debt + not-yet-invoiced usage, netted. See
                AccountRow.net_owed — showing those two separately made an
                account that had just been paid off still read as owing. */}
            <span className="text-muted-foreground">Owes now</span>
            <span className="text-right">
              <Money amount={account.net_owed} zero="settled" />
            </span>
            {account.pending_amount > 0 && (
              <>
                <span className="pl-2 text-muted-foreground/70">not invoiced yet</span>
                <span className="text-right tabular-nums text-muted-foreground/70">
                  {formatToman(account.pending_amount)}
                </span>
              </>
            )}
            <span className="text-muted-foreground">Last synced</span>
            <span className="text-right text-muted-foreground">{formatAgo(account.last_synced_at)}</span>
          </div>

          {/* Money in/out for THIS account, in Toman, entered directly — the
              GB × rate form below is for selling volume, and having it be the
              only way in meant recording a payment required reverse-engineering
              a GB figure that multiplied out to the amount received. */}
          {canBill && (
            <div className="flex flex-col gap-2">
              {/* Primary action when there's a real number to act on: turns the
                  not-yet-invoiced amount into a real charge, in one click, no
                  typing — works the same whether this account is standalone or
                  a group member (SettleAccountButton routes to the per-member
                  endpoint when group_id is set, which settles ONLY this
                  account and leaves the rest of the group untouched). This is
                  the same action as the Accounts table's inline "Settle" —
                  surfaced here too so it's reachable without leaving this
                  panel. */}
              {account.pending_amount > 0 && (
                <SettleAccountButton
                  accountId={account.id}
                  groupId={account.group_id ?? undefined}
                  username={account.marzban_username}
                  amount={account.pending_amount}
                  currentBalance={account.payer_balance}
                  trigger={
                    <Button size="sm" className="w-full gap-1.5">
                      <CheckCircle2 className="h-4 w-4" /> Settle — {formatToman(account.pending_amount)}
                    </Button>
                  }
                />
              )}
              <div className="flex gap-2">
                <LedgerActionDialog
                  accountId={account.id}
                  customerId={account.customer_id ?? undefined}
                  groupId={account.group_id ?? undefined}
                  defaultType="credit"
                  currentBalance={account.net_owed}
                  trigger={
                    <Button size="sm" variant="outline" className="flex-1">
                      Record payment
                    </Button>
                  }
                />
                <LedgerActionDialog
                  accountId={account.id}
                  customerId={account.customer_id ?? undefined}
                  groupId={account.group_id ?? undefined}
                  defaultType="charge"
                  currentBalance={account.net_owed}
                  trigger={
                    <Button size="sm" variant="ghost">
                      Add debt
                    </Button>
                  }
                />
              </div>
            </div>
          )}
        </div>

        <div className="border-b border-border px-4 py-3">
          <BalanceSinceControl scope={{ account_id: account.id }} />
        </div>

        <AdjustSection account={account} canBill={canBill} />
        <ResetSection account={account} canBill={canBill} />
        <InvoiceSection account={account} canBill={canBill} />
        <BillingSection account={account} />
        <NextPlanSection account={account} />
        <OwnershipSection account={account} />
        {account.customer_id !== null && (
          <div className="px-1">
            <ShopLinkCard customerId={account.customer_id} />
          </div>
        )}
        <HistorySection account={account} />
        <DangerSection account={account} onClose={onClose} />
      </div>
    </>
  )
}

/* ---------------------------------------------------------------- sections */

function Section({
  icon: Icon,
  title,
  defaultOpen = false,
  children,
}: {
  icon: React.ComponentType<{ className?: string }>
  title: React.ReactNode
  defaultOpen?: boolean
  children: React.ReactNode
}) {
  const [open, setOpen] = React.useState(defaultOpen)
  return (
    <section className="border-b border-border">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="flex w-full items-center gap-2 px-4 py-2.5 text-left text-xs font-medium text-foreground hover:bg-muted/50"
      >
        <Icon className="h-3.5 w-3.5 text-muted-foreground" />
        <span className="flex-1">{title}</span>
        <ChevronDown className={cn('h-3.5 w-3.5 text-muted-foreground transition-transform', open && 'rotate-180')} />
      </button>
      {open && <div className="flex flex-col gap-3 px-4 pb-4">{children}</div>}
    </section>
  )
}

function useInvalidateAccount(accountId: number) {
  const queryClient = useQueryClient()
  return React.useCallback(() => {
    queryClient.invalidateQueries({ queryKey: ['account'] })
    queryClient.invalidateQueries({ queryKey: ['accounts'] })
    queryClient.invalidateQueries({ queryKey: ['customers'] })
    queryClient.invalidateQueries({ queryKey: ['groups'] })
    queryClient.invalidateQueries({ queryKey: ['ledger'] })
    queryClient.invalidateQueries({ queryKey: ['reports'] })
    queryClient.invalidateQueries({ queryKey: ['account', accountId, 'events'] })
  }, [queryClient, accountId])
}

/** A number input with its unit shown INSIDE the field, not just in the
 * label above it — GB and days entry sit right next to each other in both
 * Adjust and Next plan, and a label a line above is easy to stop reading
 * once you've found the right box. The unit stays visible while typing, so
 * a value landing in the wrong field (50 meant as GB typed into the days
 * box) reads as "50 days" immediately, before submitting — not after. */
function UnitInput({
  unit,
  className,
  ...props
}: React.InputHTMLAttributes<HTMLInputElement> & { unit: string }) {
  return (
    <div className="relative">
      <Input type="number" className={cn('pr-10', className)} {...props} />
      <span className="pointer-events-none absolute right-2.5 top-1/2 -translate-y-1/2 text-[11px] font-medium text-muted-foreground">
        {unit}
      </span>
    </div>
  )
}

const DAY_PRESETS = [7, 31, -7]
const GB_PRESETS = [10, 30, 50]

function AdjustSection({ account, canBill }: { account: AccountRow; canBill: boolean }) {
  const [extendDays, setExtendDays] = React.useState('')
  const [extendGb, setExtendGb] = React.useState('')
  const [note, setNote] = React.useState('')
  const [recordCharge, setRecordCharge] = React.useState(true)
  const [chargeAmount, setChargeAmount] = React.useState('')
  const [chargeTouched, setChargeTouched] = React.useState(false)
  const invalidate = useInvalidateAccount(account.id)

  const rate = account.effective_rate > 0 ? account.effective_rate : null
  const suggestedCharge = rate && extendGb && Number(extendGb) > 0 ? Number(extendGb) * rate : 0

  React.useEffect(() => {
    if (!chargeTouched) setChargeAmount(suggestedCharge > 0 ? String(Math.round(suggestedCharge)) : '')
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [suggestedCharge])

  const mutation = useMutation({
    mutationFn: async () => {
      // MONEY-ADJ-1: the charge goes FIRST, then the adjust carries
      // bill_added_gb=true so the backend marks the added GB billed in the
      // same transaction as the size change. The old order (adjust, then a
      // separate ledger charge) left the added GB showing as pending too, and
      // the next settle billed it a second time (live: 300,000 T charged
      // twice for one +60GB on account 39). If the adjust fails after the
      // charge landed, the money is VISIBLE in the ledger (the safe
      // direction) — the operator credits it back or retries the adjust.
      const chargePosted = recordCharge && canBill && !!chargeAmount && Number(chargeAmount) > 0
      if (chargePosted) {
        await ledgerApi.create({
          type: 'charge',
          amount: Number(chargeAmount),
          customer_id: account.customer_id ?? undefined,
          group_id: account.group_id ?? undefined,
          account_id: account.id,
          note: note || `+${extendGb}GB for ${account.marzban_username}`,
        })
      }
      const updated = await accountsApi.adjust(account.id, {
        extend_days: extendDays ? Number(extendDays) : undefined,
        extend_gb: extendGb ? Number(extendGb) : undefined,
        note: note || undefined,
        bill_added_gb: chargePosted,
      }).catch((err) => {
        if (chargePosted) {
          toast.error('The charge was recorded, but the adjust itself failed — credit it back by hand or retry the adjust.')
        }
        throw err
      })
      return updated
    },
    onSuccess: () => {
      toast.success(`Updated ${account.marzban_username}`)
      invalidate()
      setExtendDays('')
      setExtendGb('')
      setNote('')
      setChargeAmount('')
      setChargeTouched(false)
    },
    onError: (err) => toast.error(apiErrorMessage(err)),
  })

  const clearExpireMutation = useMutation({
    mutationFn: () =>
      accountsApi.adjust(account.id, {
        set_expire: 0,
        note: note || 'Cleared expiry (never)',
      }),
    onSuccess: () => {
      toast.success(`Cleared expiry for ${account.marzban_username}`)
      invalidate()
      setExtendDays('')
      setNote('')
    },
    onError: (err) => toast.error(apiErrorMessage(err)),
  })

  // "Record a debt" defaults checked so adding GB bills it by default — but if
  // the operator leaves the amount blank (e.g. no rate configured anywhere in
  // the account/group/default chain), the checkbox alone does nothing: the box
  // stays checked, looking like debt will be recorded, while the mutation above
  // silently skips posting any charge. Block submission instead of failing quietly.
  const chargeBlocked = recordCharge && canBill && !!extendGb && Number(extendGb) > 0 && !(chargeAmount && Number(chargeAmount) > 0)
  const canSubmit = ((!!extendDays && Number(extendDays) !== 0) || (!!extendGb && Number(extendGb) !== 0)) && !chargeBlocked

  return (
    <Section icon={CalendarClock} title="Adjust time / data" defaultOpen>
      {/* GB before days, everywhere in this panel (matches Next plan below) —
          the two sections used to disagree on the order, which is exactly
          what made a value meant for one field land in the other. */}
      <div className="grid grid-cols-2 gap-3">
        <div className="flex flex-col gap-1.5">
          <Label htmlFor="insp-gb" className="text-xs">GB ±</Label>
          <UnitInput id="insp-gb" unit="GB" value={extendGb || ''} onChange={(e) => setExtendGb(e.target.value)} placeholder="10" />
          <div className="flex gap-1">
            {GB_PRESETS.map((g) => (
              <button
                key={g}
                type="button"
                onClick={() => setExtendGb(String(g))}
                className="rounded border border-border bg-muted/60 px-1.5 py-0.5 text-[11px] tabular-nums text-muted-foreground hover:bg-accent hover:text-foreground"
              >
                +{g}
              </button>
            ))}
          </div>
        </div>
        <div className="flex flex-col gap-1.5">
          <Label htmlFor="insp-days" className="text-xs">Days ±</Label>
          <UnitInput id="insp-days" unit="days" value={extendDays || ''} onChange={(e) => setExtendDays(e.target.value)} placeholder="31" />
          <div className="flex flex-wrap gap-1">
            {DAY_PRESETS.map((d) => (
              <button
                key={d}
                type="button"
                onClick={() => setExtendDays(String(d))}
                className="rounded border border-border bg-muted/60 px-1.5 py-0.5 text-[11px] tabular-nums text-muted-foreground hover:bg-accent hover:text-foreground"
              >
                {d > 0 ? `+${d}` : d}
              </button>
            ))}
            {account.expire !== null && (
              <button
                type="button"
                disabled={clearExpireMutation.isPending || mutation.isPending}
                onClick={() => {
                  if (window.confirm(`Remove expiry date for ${account.marzban_username}? It will never expire by time.`)) {
                    clearExpireMutation.mutate()
                  }
                }}
                className="rounded border border-border bg-muted/60 px-1.5 py-0.5 text-[11px] text-muted-foreground hover:bg-accent hover:text-foreground disabled:opacity-50"
              >
                {clearExpireMutation.isPending ? 'Clearing…' : 'Never expire'}
              </button>
            )}
          </div>
        </div>
      </div>

      {Number(extendGb) > 0 && (
        <div className="rounded-md border border-border bg-muted/40 p-2.5 text-xs">
          <label className="flex items-start gap-2">
            <input
              type="checkbox"
              className="mt-0.5"
              checked={recordCharge}
              disabled={!canBill}
              onChange={(e) => setRecordCharge(e.target.checked)}
            />
            <span className="flex-1">
              {canBill ? (
                <>
                  Also record a debt for this data
                  {rate ? (
                    <span className="text-muted-foreground"> ({extendGb} GB × {formatToman(rate)}/GB)</span>
                  ) : (
                    <span className="text-muted-foreground"> — no rate set, enter an amount</span>
                  )}
                </>
              ) : (
                <span className="text-muted-foreground">Assign this account to a customer to bill this data</span>
              )}
            </span>
          </label>
          {recordCharge && canBill && (
            <>
              <Input
                type="number"
                min={0}
                className="mt-2"
                value={chargeAmount || ''}
                onChange={(e) => {
                  setChargeTouched(true)
                  setChargeAmount(e.target.value)
                }}
                placeholder="Amount in Toman"
              />
              {chargeBlocked && (
                <p className="mt-1.5 text-[11px] text-destructive">
                  Enter an amount to record debt, or uncheck the box to skip billing this addition.
                </p>
              )}
            </>
          )}
        </div>
      )}

      <Input value={note || ''} onChange={(e) => setNote(e.target.value)} placeholder="Note (kept in history) — optional" />
      <Button size="sm" onClick={() => mutation.mutate()} disabled={!canSubmit || mutation.isPending}>
        {mutation.isPending ? 'Applying…' : 'Apply to Marzban'}
      </Button>
    </Section>
  )
}

function ResetSection({ account, canBill }: { account: AccountRow; canBill: boolean }) {
  const [chargeAmount, setChargeAmount] = React.useState('')
  const [note, setNote] = React.useState('')
  const [prefilled, setPrefilled] = React.useState(false)
  const invalidate = useInvalidateAccount(account.id)
  const isPayg = account.effective_billing_mode === 'payg'

  const invoiceQuery = useQuery({
    queryKey: ['account', account.id, 'invoice'],
    queryFn: () => accountsApi.invoice(account.id),
  })

  React.useEffect(() => {
    if (invoiceQuery.data && !prefilled) {
      setChargeAmount(invoiceQuery.data.amount > 0 ? String(invoiceQuery.data.amount) : '')
      setPrefilled(true)
    }
  }, [invoiceQuery.data, prefilled])

  const resetMutation = useMutation({
    mutationFn: () =>
      accountsApi.reset(account.id, {
        charge_amount: chargeAmount ? Number(chargeAmount) : undefined,
        note: note || undefined,
      }),
    onSuccess: () => {
      toast.success(`Reset ${account.marzban_username}${chargeAmount ? ` — charged ${formatToman(Number(chargeAmount))}` : ''}`)
      invalidate()
      setNote('')
    },
    onError: (err) => toast.error(apiErrorMessage(err)),
  })

  // SettleAccountButton itself routes to the per-member endpoint when
  // group_id is set, so this no longer needs to exclude grouped accounts —
  // it only needs *something* to bill against.
  const canSettle = canBill

  return (
    <Section icon={RotateCcw} title="Reset usage cycle">
      <div className="rounded-md border border-border bg-muted/40 p-2.5 text-xs">
        {invoiceQuery.isLoading ? (
          <span className="text-muted-foreground">Calculating pending amount…</span>
        ) : invoiceQuery.data ? (
          <div className="flex items-center justify-between gap-2">
            <span className="text-muted-foreground">
              {invoiceQuery.data.billable_gb} GB × {formatToman(invoiceQuery.data.rate_per_gb)}/GB
              {isPayg ? ` since ${invoiceQuery.data.since ? formatDate(invoiceQuery.data.since) : 'the start'}` : ' (this package)'}
            </span>
            <span className="font-semibold tabular-nums">{formatToman(invoiceQuery.data.amount)}</span>
          </div>
        ) : null}
      </div>
      <p className="text-[11px] leading-relaxed text-muted-foreground">
        Sets used traffic back to 0 in Marzban and starts a new billing cycle. The suggested charge above is
        prefilled — edit or clear it before confirming.
      </p>
      <div className="grid grid-cols-2 gap-3">
        <Input
          type="number"
          min={0}
          value={chargeAmount || ''}
          onChange={(e) => setChargeAmount(e.target.value)}
          placeholder="Charge (Toman)"
        />
        <Input value={note || ''} onChange={(e) => setNote(e.target.value)} placeholder="Note — optional" />
      </div>
      <div className="flex gap-2">
        <Button size="sm" variant="outline" className="flex-1" onClick={() => resetMutation.mutate()} disabled={resetMutation.isPending}>
          {resetMutation.isPending ? 'Resetting…' : chargeAmount ? `Reset & charge ${formatToman(Number(chargeAmount))}` : 'Reset only'}
        </Button>
        {canSettle && invoiceQuery.data && invoiceQuery.data.amount > 0 && (
          <SettleAccountButton
            accountId={account.id}
            groupId={account.group_id ?? undefined}
            username={account.marzban_username}
            amount={invoiceQuery.data.amount}
            currentBalance={account.payer_balance}
            trigger={
              <Button
                size="sm"
                variant="ghost"
                title={
                  isPayg
                    ? 'Post the current pending amount as a charge and roll the billing baseline forward — for payg this also resets the live usage meter in Marzban, same as the automatic settlements'
                    : 'Post the current pending amount as a charge and roll the billing baseline forward, without resetting the quota in Marzban'
                }
              >
                {isPayg ? 'Charge & reset meter' : 'Charge without reset'}
              </Button>
            }
          />
        )}
      </div>
    </Section>
  )
}

function InvoiceSection({ account, canBill }: { account: AccountRow; canBill: boolean }) {
  const [type, setType] = React.useState<LedgerType>('charge')
  const [volumeGb, setVolumeGb] = React.useState('')
  const [price, setPrice] = React.useState(account.effective_rate ? String(account.effective_rate) : '')
  const [period, setPeriod] = React.useState('')
  const [note, setNote] = React.useState('')
  // The amount is the source of truth, NOT the GB × rate product. GB × rate
  // merely fills it in as a convenience for "sold N GB at the usual rate" —
  // any real figure (a rounded price, a discount, an odd cash amount) can be
  // typed straight in, instead of hunting for a GB number that happens to
  // multiply out to it.
  const [amountInput, setAmountInput] = React.useState('')
  const [amountTouched, setAmountTouched] = React.useState(false)
  const invalidate = useInvalidateAccount(account.id)

  const computedFromGb = (Number(volumeGb) || 0) * (Number(price) || 0)
  React.useEffect(() => {
    if (!amountTouched) setAmountInput(computedFromGb > 0 ? String(Math.round(computedFromGb)) : '')
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [computedFromGb])

  const amount = Number(amountInput) || 0

  const mutation = useMutation({
    mutationFn: () => {
      // Posts with the account's own customer_id/group_id as-is — never
      // resolving the group's representative as a customer fallback — so the
      // entry shows up in the same balance this account's row displays.
      const parts: string[] = []
      if (Number(volumeGb) > 0) parts.push(`${volumeGb} GB × ${formatToman(Number(price) || 0)}/GB`)
      if (period) parts.push(`for ${period}`)
      if (note) parts.push(`— ${note}`)
      return ledgerApi.create({
        type,
        amount: Math.round(amount * 100) / 100,
        customer_id: account.customer_id ?? undefined,
        group_id: account.group_id ?? undefined,
        account_id: account.id,
        note: parts.join(' ') || undefined,
      })
    },
    onSuccess: () => {
      toast.success(`${type === 'charge' ? 'Charged' : 'Credited'} ${formatToman(amount)} for ${account.marzban_username}`)
      invalidate()
      setVolumeGb('')
      setPeriod('')
      setNote('')
      setAmountInput('')
      setAmountTouched(false)
    },
    onError: (err) => toast.error(apiErrorMessage(err)),
  })

  return (
    <Section icon={Receipt} title="Record an invoice">
      {!canBill && (
        <p className="text-[11px] text-muted-foreground">
          This account isn't assigned to a customer or group yet — assign one below before invoicing it.
        </p>
      )}
      <div className="grid grid-cols-2 gap-1 rounded-md bg-muted p-0.5">
        {(['charge', 'credit'] as const).map((t) => (
          <button
            key={t}
            type="button"
            onClick={() => setType(t)}
            className={cn(
              'flex items-center justify-center gap-1.5 rounded px-2 py-1 text-xs font-medium transition-colors',
              type === t ? 'bg-card text-foreground shadow-sm' : 'text-muted-foreground hover:text-foreground',
            )}
          >
            {t === 'charge' ? <ArrowUpCircle className="h-3.5 w-3.5 text-destructive" /> : <ArrowDownCircle className="h-3.5 w-3.5 text-success" />}
            {t === 'charge' ? 'Debt (بدهی)' : 'Credit (طلب)'}
          </button>
        ))}
      </div>
      <div className="flex flex-col gap-1.5">
        <Label className="text-xs" htmlFor="insp-inv-amount">Amount (Toman)</Label>
        <Input
          id="insp-inv-amount"
          type="number"
          min={0}
          value={amountInput || ''}
          onChange={(e) => {
            setAmountTouched(true)
            setAmountInput(e.target.value)
          }}
          placeholder="150000"
        />
      </div>
      <div className="grid grid-cols-2 gap-3">
        <div className="flex flex-col gap-1.5">
          <Label className="text-xs" htmlFor="insp-inv-gb">Volume (GB) — optional</Label>
          <Input id="insp-inv-gb" type="number" min={0} value={volumeGb || ''} onChange={(e) => setVolumeGb(e.target.value)} placeholder="0" />
        </div>
        <div className="flex flex-col gap-1.5">
          <Label className="text-xs" htmlFor="insp-inv-price">Price (T/GB)</Label>
          <Input id="insp-inv-price" type="number" min={0} value={price || ''} onChange={(e) => setPrice(e.target.value)} placeholder="0" />
        </div>
      </div>
      <p className="text-[11px] text-muted-foreground">
        Filling volume × price just calculates the amount above for you — edit it directly for any other figure.
      </p>
      <div className="grid grid-cols-2 gap-3">
        <Input value={period || ''} onChange={(e) => setPeriod(e.target.value)} placeholder="Period, e.g. Mordad 1405" />
        <Input value={note || ''} onChange={(e) => setNote(e.target.value)} placeholder="Note — optional" />
      </div>
      <Button size="sm" onClick={() => mutation.mutate()} disabled={mutation.isPending || !canBill || amount <= 0}>
        {mutation.isPending ? 'Saving…' : `${type === 'charge' ? 'Add debt' : 'Add credit'} — ${formatToman(amount)}`}
      </Button>
    </Section>
  )
}

function BillingSection({ account }: { account: AccountRow }) {
  const isGrouped = account.group_id !== null
  const isEffectivePayg = account.effective_billing_mode === 'payg'
  const [rateInput, setRateInput] = React.useState(account.rate_per_gb != null ? String(account.rate_per_gb) : '')
  const [billingMode, setBillingMode] = React.useState<BillingMode>(account.billing_mode)
  const [autoRenewEnabled, setAutoRenewEnabled] = React.useState(account.auto_renew_enabled)
  const invalidate = useInvalidateAccount(account.id)

  const mutation = useMutation({
    mutationFn: () =>
      accountsApi.updateBilling(account.id, {
        // Grouped accounts always follow their group's billing mode; do not mutate the inert field.
        ...(isGrouped ? {} : { billing_mode: billingMode }),
        auto_renew_enabled: autoRenewEnabled,
        ...(rateInput ? { rate_per_gb: Number(rateInput) } : { clear_rate: true }),
      }),
    onSuccess: () => {
      toast.success(`Updated billing for ${account.marzban_username}`)
      invalidate()
    },
    onError: (err) => toast.error(apiErrorMessage(err)),
  })

  return (
    <Section icon={Tag} title="Billing rate & mode">
      <div className="flex flex-col gap-1.5">
        <Label className="text-xs" htmlFor="insp-rate">Own rate (Toman/GB)</Label>
        <Input id="insp-rate" type="number" value={rateInput || ''} onChange={(e) => setRateInput(e.target.value)} placeholder="blank = inherit" />
        <p className="text-[11px] leading-relaxed text-muted-foreground">
          Blank inherits {account.group_id ? "the group's rate, then " : ''}the dashboard default. A value here overrides
          both — e.g. a per-account discount inside a group. <strong>0 means this account is free</strong>: it is billed
          nothing, here or by the monthly job, while every other account of the same customer bills normally.
        </p>
        {rateInput.trim() === '0' && (
          <p className="text-[11px] font-medium text-muted-foreground">
            Free account — nothing will ever be charged for it.
          </p>
        )}
      </div>
      <div className="flex flex-col gap-1.5">
        <Label className="text-xs">Billing mode</Label>
        <Select
          value={isGrouped ? account.effective_billing_mode : billingMode}
          onValueChange={(v) => setBillingMode(v as BillingMode)}
          disabled={isGrouped}
        >
          <SelectTrigger>
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="prepay">Prepay — charged manually when a package is sold</SelectItem>
            <SelectItem value="payg">Pay-as-you-go — reset suggests a charge for actual usage</SelectItem>
          </SelectContent>
        </Select>
        {isGrouped && (
          <p className="text-[11px] leading-relaxed font-medium text-warning">
            Controlled by group «{account.group_name ?? `#${account.group_id}`}» ({BILLING_MODE_LABEL[account.effective_billing_mode]}).
            Change billing mode in the group's settings.
          </p>
        )}
      </div>
      <label className="flex cursor-pointer items-start gap-2 rounded-md border border-border bg-muted/40 p-2.5 text-xs">
        <Checkbox checked={autoRenewEnabled} onCheckedChange={(v) => setAutoRenewEnabled(v === true)} className="mt-0.5" />
        <span className="flex-1">
          <span className="font-medium">Auto-renew</span>
          <p className="mt-0.5 text-muted-foreground">
            Off means this account is never auto-queued for renewal near quota/expiry, no matter how close it gets —
            renew it by hand, every time. Use for comp/staff/family accounts you don't want auto-priced.
          </p>
          {isEffectivePayg && (
            <p className="mt-1 font-medium text-warning">
              Not used in Pay-as-you-go mode — PAYG accounts have no fixed package to auto-renew (they only auto-reset
              when hitting their data cap).
            </p>
          )}
        </span>
      </label>
      <Button size="sm" variant="outline" onClick={() => mutation.mutate()} disabled={mutation.isPending}>
        {mutation.isPending ? 'Saving…' : 'Save billing'}
      </Button>
    </Section>
  )
}

function OwnershipSection({ account }: { account: AccountRow }) {
  const [customerId, setCustomerId] = React.useState(account.customer_id ? String(account.customer_id) : NONE)
  const [groupId, setGroupId] = React.useState(account.group_id ? String(account.group_id) : NONE)
  const [role, setRole] = React.useState<AccountRole>(account.role)
  const invalidate = useInvalidateAccount(account.id)

  const customersQuery = useQuery({ queryKey: ['customers'], queryFn: () => customersApi.list() })
  const groupsQuery = useQuery({ queryKey: ['groups'], queryFn: () => groupsApi.list() })

  const mutation = useMutation({
    mutationFn: () =>
      accountsApi.updateRelationship(account.id, {
        customer_id: customerId === NONE ? null : Number(customerId),
        group_id: groupId === NONE ? null : Number(groupId),
        role,
      }),
    onSuccess: () => {
      toast.success(`Updated ownership for ${account.marzban_username}`)
      invalidate()
    },
    onError: (err) => toast.error(apiErrorMessage(err)),
  })

  return (
    <Section icon={Link2} title="Ownership">
      <div className="flex flex-col gap-1.5">
        <Label className="text-xs">Customer</Label>
        <SearchableSelect
          value={customerId}
          onValueChange={setCustomerId}
          placeholder="Unassigned"
          searchPlaceholder="Search customers…"
          options={[
            { value: NONE, label: 'Unassigned' },
            ...(customersQuery.data ?? []).map((c) => ({ value: String(c.id), label: c.name })),
          ]}
        />
      </div>
      <div className="flex flex-col gap-1.5">
        <Label className="text-xs">Group (billed together)</Label>
        <SearchableSelect
          value={groupId}
          onValueChange={setGroupId}
          placeholder="None"
          searchPlaceholder="Search groups…"
          options={[
            { value: NONE, label: 'None' },
            ...(groupsQuery.data ?? []).map((g) => ({ value: String(g.id), label: g.name })),
          ]}
        />
      </div>
      <div className="flex flex-col gap-1.5">
        <Label className="text-xs">Role</Label>
        <Select value={role} onValueChange={(v) => setRole(v as AccountRole)}>
          <SelectTrigger>
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="primary">Primary — the billing contact</SelectItem>
            <SelectItem value="sub">Sub-account — e.g. a family member</SelectItem>
          </SelectContent>
        </Select>
      </div>
      <Button size="sm" variant="outline" onClick={() => mutation.mutate()} disabled={mutation.isPending}>
        {mutation.isPending ? 'Saving…' : 'Save ownership'}
      </Button>
    </Section>
  )
}

const KEEP_CURRENT_BILLING_MODE = '__keep__'

const BILLING_MODE_LABEL: Record<BillingMode, string> = {
  prepay: 'Prepay',
  payg: 'Pay-as-you-go',
}

function NextPlanSection({ account }: { account: AccountRow }) {
  const invalidate = useInvalidateAccount(account.id)
  const queryClient = useQueryClient()

  const planQuery = useQuery({
    queryKey: ['account', account.id, 'next-plan'],
    queryFn: () => accountsApi.getNextPlan(account.id),
  })

  const setMutation = useMutation({
    mutationFn: (body: { data_limit_gb: number; duration_days: number; billing_mode?: BillingMode | null }) =>
      accountsApi.setNextPlan(account.id, body),
    onSuccess: () => {
      toast.success('Next plan queued')
      queryClient.invalidateQueries({ queryKey: ['account', account.id, 'next-plan'] })
      invalidate()
      setGb('')
      setDays('31')
    },
    onError: (err) => toast.error(apiErrorMessage(err)),
  })

  const cancelMutation = useMutation({
    mutationFn: () => accountsApi.cancelNextPlan(account.id),
    onSuccess: () => {
      toast.success('Next plan cancelled')
      queryClient.invalidateQueries({ queryKey: ['account', account.id, 'next-plan'] })
      invalidate()
    },
    onError: (err) => toast.error(apiErrorMessage(err)),
  })

  const [gb, setGb] = React.useState('')
  // Pre-filled, not just a placeholder — one real default the operator only
  // has to touch when a plan genuinely isn't a month, instead of a value
  // that's easy to type into the wrong (GB) field out of habit.
  const [days, setDays] = React.useState('31')
  const [billingMode, setBillingMode] = React.useState<string>(KEEP_CURRENT_BILLING_MODE)

  const plan = planQuery.data

  return (
    <Section icon={Layers} title="Next plan">
      {plan ? (
        <div className="flex flex-col gap-2">
          <div className="rounded-lg border border-border bg-muted/30 p-3">
            <div className="flex items-center justify-between">
              <div>
                <p className="text-sm font-medium">{plan.data_limit_gb} GB / {plan.duration_days} days</p>
                <p className="text-xs text-muted-foreground">
                  Queued {formatAgo(plan.created_at)}
                </p>
              </div>
              <Badge variant="outline" className="text-xs">pending</Badge>
            </div>
            <p className="mt-2 text-xs text-muted-foreground">
              {account.status === 'limited' || account.status === 'expired'
                ? 'Will activate on next sync cycle.'
                : 'Activates when current plan ends (limited or expired).'}
              {plan.billing_mode && ` Also switches billing to ${BILLING_MODE_LABEL[plan.billing_mode]}.`}
            </p>
          </div>
          <Button
            size="sm"
            variant="destructive"
            onClick={() => cancelMutation.mutate()}
            disabled={cancelMutation.isPending}
          >
            Cancel next plan
          </Button>
        </div>
      ) : (
        <div className="flex flex-col gap-2">
          <p className="text-xs text-muted-foreground">
            Queue a plan to auto-activate when this account's time or data runs out.
          </p>
          <div className="grid grid-cols-2 gap-2">
            <div>
              <Label className="text-xs">Data (GB)</Label>
              <UnitInput
                unit="GB"
                min={1}
                step={1}
                placeholder="e.g. 50"
                value={gb}
                onChange={(e) => setGb(e.target.value)}
              />
            </div>
            <div>
              <Label className="text-xs">Duration (days)</Label>
              <UnitInput
                unit="days"
                min={1}
                max={365}
                step={1}
                placeholder="e.g. 31"
                value={days}
                onChange={(e) => setDays(e.target.value)}
              />
            </div>
          </div>
          {/* Says back exactly what's about to be queued, in plain words, right
              above the button — the fastest way to catch "50 GB / 31 days"
              having become "31 GB / 50 days" before it's submitted, not after. */}
          {gb && days && Number(gb) > 0 && Number(days) > 0 && (
            <p className="text-[11px] text-muted-foreground">
              Queues <span className="font-medium text-foreground">{gb} GB</span> for{' '}
              <span className="font-medium text-foreground">{days} days</span>.
            </p>
          )}
          <div>
            <Label className="text-xs">Billing mode for this plan</Label>
            <Select value={billingMode} onValueChange={setBillingMode}>
              <SelectTrigger>
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={KEEP_CURRENT_BILLING_MODE}>
                  Keep current ({BILLING_MODE_LABEL[account.billing_mode]})
                </SelectItem>
                <SelectItem value="prepay">Prepay — charged manually when a package is sold</SelectItem>
                <SelectItem value="payg">Pay-as-you-go — bills actual usage</SelectItem>
              </SelectContent>
            </Select>
          </div>
          <Button
            size="sm"
            disabled={!gb || !days || Number(gb) <= 0 || Number(days) <= 0 || setMutation.isPending}
            onClick={() =>
              setMutation.mutate({
                data_limit_gb: Number(gb),
                duration_days: Number(days),
                billing_mode: billingMode === KEEP_CURRENT_BILLING_MODE ? null : (billingMode as BillingMode),
              })
            }
          >
            Queue next plan
          </Button>
        </div>
      )}
    </Section>
  )
}

function HistorySection({ account }: { account: AccountRow }) {
  const eventsQuery = useQuery({
    queryKey: ['account', account.id, 'events'],
    queryFn: () => accountsApi.events(account.id),
  })
  const ledgerQuery = useQuery({
    queryKey: ['ledger', { accountId: account.id }],
    queryFn: () => ledgerApi.list({ account_id: account.id }),
  })
  // This account's OWN rate changes only — what it INHERITS (group rate,
  // then dashboard default) reads from the effective-rate chain and is shown
  // on the group/settings surfaces, not here.
  const rateChangesQuery = useQuery({
    queryKey: ['settings', 'rate-changes', { account_id: account.id }],
    queryFn: () => settingsApi.rateChanges({ account_id: account.id }),
  })

  type HistoryRow = {
    key: string
    date: string
    label: string
    detail: string | null
    money?: { type: LedgerType; amount: number }
    source?: LedgerSource
    created_by?: string | null
  }
  const rows: HistoryRow[] = React.useMemo(() => {
    const evts: HistoryRow[] = (eventsQuery.data ?? []).map((e) => ({
      key: `e${e.id}`,
      date: e.date,
      label: e.action.replace(/_/g, ' '),
      detail: e.detail,
      source: e.source,
      created_by: e.created_by,
    }))
    const money: HistoryRow[] = (ledgerQuery.data ?? []).map((l) => ({
      key: `l${l.id}`,
      date: l.date,
      label: l.type === 'charge' ? 'debt recorded' : 'payment received',
      detail: l.note,
      money: { type: l.type, amount: l.amount },
      source: l.source,
      created_by: l.created_by,
    }))
    const rates: HistoryRow[] = (rateChangesQuery.data ?? []).map((rc) => ({
      key: `r${rc.id}`,
      date: rc.created_at,
      label: 'rate change',
      detail: `${rc.old_rate != null ? formatToman(rc.old_rate) : 'unset'} → ${rc.new_rate != null ? formatToman(rc.new_rate) : 'unset'} /GB`,
      source: 'web' as LedgerSource,
      created_by: rc.created_by,
    }))
    return [...evts, ...money, ...rates].sort((a, b) => new Date(b.date).getTime() - new Date(a.date).getTime()).slice(0, 30)
  }, [eventsQuery.data, ledgerQuery.data, rateChangesQuery.data])

  return (
    <Section icon={History} title="History">
      {rows.length === 0 && <p className="text-xs text-muted-foreground">Nothing recorded yet.</p>}
      <ol className="flex flex-col">
        {rows.map((r) => (
          <li key={r.key} className="flex gap-2.5 border-l border-border py-1.5 pl-3 text-xs [&:first-child]:pt-0">
            <div className="min-w-0 flex-1">
              <div className="flex items-baseline justify-between gap-2">
                <span className="font-medium capitalize">
                  {r.label}
                  {/* Attribution: which operator / which channel made this
                      happen. Web rows name the operator; sync/bot/delegate
                      rows carry their own channel label instead. Old rows
                      (created_by NULL) show nothing rather than a guess. */}
                  {r.source && r.source !== 'web' && (
                    <span className="ml-1.5 rounded bg-muted px-1 py-px text-[10px] font-normal normal-case text-muted-foreground">
                      {r.source}
                    </span>
                  )}
                  {r.source === 'web' && r.created_by && (
                    <span className="ml-1.5 rounded bg-muted px-1 py-px text-[10px] font-normal text-muted-foreground">
                      {r.created_by}
                    </span>
                  )}
                </span>
                <span className="shrink-0 text-[11px] text-muted-foreground">{formatAgo(r.date)}</span>
              </div>
              {r.money ? (
                <span className={cn('tabular-nums', r.money.type === 'charge' ? 'text-destructive' : 'text-success')}>
                  {r.money.type === 'charge' ? '+' : '−'}
                  {formatToman(r.money.amount)}
                </span>
              ) : null}
              {r.detail && <p className="truncate text-muted-foreground" title={r.detail}>{r.detail}</p>}
            </div>
          </li>
        ))}
      </ol>
      {/* The recent-rows list answers "what happened"; this answers "how is
          the money trending" — same History section, no extra trip to /history. */}
      <ChargeHistoryPreview accountIds={[account.id]} />
    </Section>
  )
}

function DangerSection({ account, onClose }: { account: AccountRow; onClose: () => void }) {
  const queryClient = useQueryClient()

  const mutation = useMutation({
    mutationFn: () => accountsApi.deleteAccount(account.id),
    onSuccess: () => {
      toast.success(`Deleted ${account.marzban_username}`)
      // The account is gone — closing the panel and invalidating the list
      // queries (not just this one account's, which no longer exists) is
      // the same cleanup useInvalidateAccount does for every other mutation
      // here, plus the close this specific case needs.
      queryClient.invalidateQueries({ queryKey: ['accounts'] })
      queryClient.invalidateQueries({ queryKey: ['customers'] })
      queryClient.invalidateQueries({ queryKey: ['groups'] })
      queryClient.invalidateQueries({ queryKey: ['reports'] })
      onClose()
    },
    onError: (err) => toast.error(apiErrorMessage(err)),
  })

  return (
    <Section icon={Trash2} title="Danger zone">
      <p className="text-[11px] leading-relaxed text-muted-foreground">
        Permanently removes this Marzban user. Irreversible — there is no undo. Ledger/history
        entries about this account stay intact and remain visible from wherever they're
        referenced; the account itself just stops showing up as a live one.
      </p>
      <Button
        size="sm"
        variant="destructive"
        disabled={mutation.isPending}
        onClick={() => {
          if (window.confirm(`Permanently delete ${account.marzban_username}? This cannot be undone.`)) {
            mutation.mutate()
          }
        }}
      >
        {mutation.isPending ? 'Deleting…' : `Delete ${account.marzban_username}`}
      </Button>
    </Section>
  )
}
