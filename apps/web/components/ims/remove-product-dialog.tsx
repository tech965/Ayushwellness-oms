"use client"

import * as React from "react"
import { toast } from "sonner"

import { fmt, useDebounced } from "@/components/ims/common"
import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { getApiErrorMessage } from "@/lib/api-client"
import { useRemoveProduct, useStock } from "@/services/ims"

/** Takes a whole product (all its SKUs) out of the stock list. A product that
 * still holds stock cannot be removed: move it out or adjust it first, so no
 * stock is ever hidden. Its history is kept and it can be restored. */
export function RemoveProductDialog({ onClose }: { onClose: () => void }) {
  const [q, setQ] = React.useState("")
  const [pick, setPick] = React.useState<{ id: string; name: string } | null>(null)
  const dq = useDebounced(q)
  const stock = useStock({ q: dq, page: 1, page_size: 8 })
  const remove = useRemoveProduct()

  function confirm() {
    if (!pick) return
    remove.mutate(pick.id, {
      onSuccess: (r) => {
        toast.success(`${r.name} removed. Its stock history is kept; use Include inactive → Restore to bring it back.`)
        onClose()
      },
      onError: (e) => toast.error(getApiErrorMessage(e)),
    })
  }

  return (
    <Dialog open onOpenChange={(o) => !o && !remove.isPending && onClose()}>
      <DialogContent className="max-h-[90vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>Remove product</DialogTitle>
          <DialogDescription>
            Takes the product and all its SKUs off the stock list. Only possible when its stock is zero. History is kept.
          </DialogDescription>
        </DialogHeader>
        {pick ? (
          <p className="text-sm">
            Remove <strong>{pick.name}</strong>? New stock can no longer be added to it. You can restore it later.
          </p>
        ) : (
          <div className="space-y-2">
            <Input aria-label="Search product" placeholder="Search product…" value={q} onChange={(e) => setQ(e.target.value)} />
            {stock.isLoading && <p className="text-muted-foreground text-sm">Loading…</p>}
            {stock.data?.items.length === 0 && <p className="text-muted-foreground text-sm">No matching product.</p>}
            <ul className="divide-y rounded-md border">
              {stock.data?.items.map((r) => (
                <li key={r.id} className="flex items-center justify-between gap-3 px-3 py-2 text-sm">
                  <span>
                    {r.name} <span className="text-muted-foreground tabular-nums">· {fmt(r.total)} in stock</span>
                  </span>
                  <Button
                    size="sm"
                    variant="outline"
                    aria-label={`Remove ${r.name}`}
                    disabled={r.total !== 0}
                    title={r.total !== 0 ? "Stock must be zero first" : undefined}
                    onClick={() => setPick({ id: r.id, name: r.name })}
                  >
                    Remove
                  </Button>
                </li>
              ))}
            </ul>
            <p className="text-muted-foreground text-xs">A product with stock cannot be removed: transfer it out or adjust it to zero first.</p>
          </div>
        )}
        <DialogFooter>
          <Button variant="outline" onClick={pick ? () => setPick(null) : onClose} disabled={remove.isPending}>
            {pick ? "Back" : "Cancel"}
          </Button>
          {pick && (
            <Button variant="destructive" onClick={confirm} disabled={remove.isPending}>
              {remove.isPending ? "Removing…" : "Remove product"}
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
