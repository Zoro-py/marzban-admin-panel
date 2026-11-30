import * as React from 'react'
import { UserPlus } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { BulkAccountDialog } from '@/components/accounts/BulkAccountDialog'

interface NewAccountDialogProps {
  defaultCustomerId?: number
  defaultGroupId?: number
  trigger?: React.ReactNode
}

/**
 * "New account": ONE account with exactly the typed username, prepay or payg
 * from its first second. 2026-11-30: this used to be its own form posting a raw
 * POST /api/accounts (no QR/link delivery, no stored subscription link, no
 * payg, a Cancel button that submitted the form). It now rides the family-batch
 * path in exact-name mode, so creation, customer assignment, the Telegram QR
 * and the copyable subscription link are the same code the batch flow uses.
 */
export function NewAccountDialog({ defaultCustomerId, defaultGroupId, trigger }: NewAccountDialogProps) {
  return (
    <BulkAccountDialog
      exact
      defaultCustomerId={defaultCustomerId}
      defaultGroupId={defaultGroupId}
      trigger={
        trigger ?? (
          <Button size="sm" className="gap-1.5">
            <UserPlus className="h-4 w-4" /> New account
          </Button>
        )
      }
    />
  )
}
