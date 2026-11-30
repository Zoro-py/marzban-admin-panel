import * as React from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { customersApi } from '@/lib/api'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { NewCustomerDialog } from '@/components/customers/NewCustomerDialog'
import { EmptyState } from '@/components/EmptyState'
import { Money } from '@/components/Money'
import { Skeleton } from '@/components/ui/skeleton'
import { Search } from 'lucide-react'
import { SincePicker } from '@/components/history/SincePicker'

export function CustomersPage() {
  React.useEffect(() => {
    document.title = 'Shiraze | Customers'
  }, [])

  // List-wide ?since= window (SincePicker): every row's owed figure becomes
  // "owed since that date", server-computed in one pass. Lives in the URL.
  const [searchParams, setSearchParams] = useSearchParams()
  const since = searchParams.get('since') ?? ''
  function setSince(v: string) {
    const next = new URLSearchParams(searchParams)
    if (v) next.set('since', v)
    else next.delete('since')
    setSearchParams(next, { replace: true })
  }

  const [showRemoved, setShowRemoved] = React.useState(false)
  const { data, isLoading } = useQuery({
    queryKey: ['customers', since, showRemoved],
    queryFn: () => customersApi.list({ ...(since ? { since } : {}), ...(showRemoved ? { include_archived: true } : {}) }),
  })
  const [search, setSearch] = React.useState('')
  const [familiesOnly, setFamiliesOnly] = React.useState(false)
  const navigate = useNavigate()

  const filtered = React.useMemo(() => {
    if (!data) return []
    const q = search.trim().toLowerCase()
    const rows = familiesOnly ? data.filter((c) => c.kind === 'family') : data
    if (!q) return rows
    return rows.filter((c) => c.name.toLowerCase().includes(q) || c.contact?.toLowerCase().includes(q))
  }, [data, search, familiesOnly])

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-lg font-semibold tracking-tight">Customers</h1>
          <p className="text-xs text-muted-foreground">
            Billing contacts — they own accounts directly, represent a group's invoice, or both.
          </p>
        </div>
        <NewCustomerDialog />
      </div>

      <SincePicker value={since} onChange={setSince} />

      <div className="flex flex-wrap items-center gap-2">
        <div className="relative w-full max-w-xs">
          <Search className="pointer-events-none absolute left-2.5 top-2 h-4 w-4 text-muted-foreground" />
          <Input placeholder="Filter customers…" value={search || ''} onChange={(e) => setSearch(e.target.value)} className="pl-8" />
        </div>
        <Button
          type="button"
          size="sm"
          variant={familiesOnly ? 'default' : 'outline'}
          aria-pressed={familiesOnly}
          onClick={() => setFamiliesOnly((v) => !v)}
        >
          Families only
        </Button>
        <Button
          type="button"
          size="sm"
          variant={showRemoved ? 'default' : 'outline'}
          aria-pressed={showRemoved}
          onClick={() => setShowRemoved((v) => !v)}
        >
          Show removed
        </Button>
      </div>

      <div className="overflow-hidden rounded-lg border border-border bg-card">
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>Name</TableHead>
              <TableHead className="hidden md:table-cell">Contact</TableHead>
              <TableHead className="hidden lg:table-cell">Represents</TableHead>
              <TableHead className="hidden text-right sm:table-cell">Accounts</TableHead>
              <TableHead className="text-right">{since ? 'Owed since' : 'Owes now'}</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {isLoading && (
              Array.from({ length: 5 }).map((_, i) => (
                <TableRow key={i}>
                  <TableCell><Skeleton className="h-4 w-32" /></TableCell>
                  <TableCell className="hidden md:table-cell"><Skeleton className="h-4 w-24" /></TableCell>
                  <TableCell className="hidden lg:table-cell"><Skeleton className="h-5 w-16" /></TableCell>
                  <TableCell className="hidden text-right sm:table-cell"><Skeleton className="h-4 w-8 ml-auto" /></TableCell>
                  <TableCell className="text-right"><Skeleton className="h-4 w-20 ml-auto" /></TableCell>
                </TableRow>
              ))
            )}
            {!isLoading && filtered.length === 0 && (
              <TableRow>
                <TableCell colSpan={5} className="py-8">
                  <EmptyState title="No customers yet." />
                </TableCell>
              </TableRow>
            )}
            {filtered.map((c) => (
              <TableRow key={c.id} className="cursor-pointer" onClick={() => navigate(`/customers/${c.id}`)}>
                <TableCell className="font-medium">
                  {c.name}
                  {c.kind === 'family' && <Badge variant="secondary" className="ml-2">Family</Badge>}
                </TableCell>
                <TableCell className="hidden text-muted-foreground md:table-cell">{c.contact ?? '—'}</TableCell>
                <TableCell className="hidden lg:table-cell">
                  {c.represented_group_names.length > 0 ? (
                    <span className="flex flex-wrap gap-1">
                      {c.represented_group_names.map((name) => (
                        <Badge key={name} variant="secondary">
                          {name}
                        </Badge>
                      ))}
                    </span>
                  ) : (
                    <span className="text-muted-foreground">—</span>
                  )}
                </TableCell>
                <TableCell className="hidden text-right tabular-nums sm:table-cell">{c.account_count}</TableCell>
                <TableCell className="text-right">
                  <Money
                    amount={(since ? c.net_owed_since : null) ?? c.net_owed}
                    zero="settled"
                    className="text-xs"
                    title={since ? `Posted since ${since} + current unbilled usage` : undefined}
                  />
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </div>
    </div>
  )
}
