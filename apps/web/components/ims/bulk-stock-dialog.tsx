"use client"

import * as React from "react"
import { Plus, Trash2 } from "lucide-react"
import { toast } from "sonner"

import { fmt, ItemPickerDialog, WarehouseSelect } from "@/components/ims/common"
import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { Textarea } from "@/components/ui/textarea"
import { getApiErrorMessage } from "@/lib/api-client"
import { newIdempotencyKey, useApprovedUnits, useBulkStockInward, useWarehouses } from "@/services/ims"
import type { ImsItem } from "@/types/ims"

interface Row {
  id: string
  item: ImsItem | null
  warehouse?: string
  quantity: string
}

const blankRow = (): Row => ({ id: newIdempotencyKey(), item: null, quantity: "" })
const wholeNumber = (v: string) => (/^\d+$/.test(v) ? Number(v) : 0)

/** Row-specific problems the server reported ({row: 1-based, message}). */
function serverRowErrors(error: unknown): Record<number, string> {
  const rows = (error as { response?: { data?: { error?: { details?: { rows?: { row: number; message: string }[] } } } } })?.response?.data?.error?.details?.rows
  return Object.fromEntries((rows ?? []).map((r) => [r.row, r.message]))
}

/** Several stock receipts in one submission. Each row has its own product,
 * warehouse and quantity; the counting unit is the product's approved unit
 * (shown, never typed). The server records every row or none. */
export function BulkStockDialog({ onClose }: { onClose: () => void }) {
  const bulk = useBulkStockInward()
  const warehouses = useWarehouses(true)
  const [rows, setRows] = React.useState<Row[]>(() => [blankRow(), blankRow()])
  const [picking, setPicking] = React.useState<string | null>(null)
  const [reference, setReference] = React.useState("")
  const [notes, setNotes] = React.useState("")
  const [review, setReview] = React.useState(false)
  const [showErrors, setShowErrors] = React.useState(false)
  const [rejected, setRejected] = React.useState<Record<number, string>>({})
  // A new key whenever the rows change; resubmitting unchanged rows replays safely.
  const [key, setKey] = React.useState(newIdempotencyKey)

  const units = useApprovedUnits(rows.flatMap((r) => (r.item ? [r.item.id] : [])))
  const unitOf = (r: Row) => (r.item ? units.data?.[r.item.id] ?? null : null)
  const warehouseName = (id?: string) => {
    const w = warehouses.data?.find((x) => x.id === id)
    return w ? `${w.name} (${w.code})` : "—"
  }

  const edit = (id: string, patch: Partial<Row>) => {
    setRows((all) => all.map((r) => (r.id === id ? { ...r, ...patch } : r)))
    setKey(newIdempotencyKey())
    setRejected({})
  }

  const problems = rows.map((r, n) => {
    if (!r.item) return "Choose a product."
    if (!r.warehouse) return "Choose a warehouse."
    if (wholeNumber(r.quantity) <= 0) return "Enter a whole quantity above zero."
    if (rows.some((o, m) => m < n && o.item?.id === r.item?.id && o.warehouse === r.warehouse)) {
      return "This product and warehouse already appear in another row."
    }
    return null
  })
  const rowError = (n: number) => rejected[n + 1] ?? (showErrors ? problems[n] : null)
  const valid = problems.every((p) => p === null)

  async function save() {
    try {
      const result = await bulk.mutateAsync({
        idempotency_key: key,
        reason: "Stock received",
        notes: [reference.trim() ? `Ref: ${reference.trim()}` : null, notes.trim() || null].filter(Boolean).join(" — ") || null,
        lines: rows.map((r) => ({
          warehouse_id: r.warehouse!,
          item_id: r.item!.id,
          quantity: wholeNumber(r.quantity),
          unit: unitOf(r),
        })),
      })
      toast.success(`Stock added for ${result.count} row${result.count === 1 ? "" : "s"}.`)
      onClose()
    } catch (e) {
      const found = serverRowErrors(e)
      setRejected(found)
      setReview(false) // back to the rows, with every entered value kept
      toast.error(Object.keys(found).length ? "Nothing was saved. Fix the marked rows." : getApiErrorMessage(e))
    }
  }

  const total = rows.reduce((n, r) => n + wholeNumber(r.quantity), 0)

  return (
    <Dialog open onOpenChange={(o) => !o && !bulk.isPending && onClose()}>
      <DialogContent className="max-h-[92vh] overflow-y-auto sm:max-w-4xl">
        <DialogHeader>
          <DialogTitle>{review ? "Review stock entries" : "Bulk add stock"}</DialogTitle>
          <DialogDescription>
            {review
              ? "Check every row. All rows are saved together, or none are."
              : "One row per product and warehouse. Every row is kept in Inventory History as its own receipt."}
          </DialogDescription>
        </DialogHeader>

        {review ? (
          <div className="space-y-3">
            <div className="overflow-x-auto rounded-md border">
              <Table aria-label="Review of stock entries">
                <TableHeader>
                  <TableRow>
                    <TableHead>#</TableHead>
                    <TableHead>Product</TableHead>
                    <TableHead>Warehouse</TableHead>
                    <TableHead className="text-right">Quantity</TableHead>
                    <TableHead>Unit</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {rows.map((r, n) => (
                    <TableRow key={r.id}>
                      <TableCell>{n + 1}</TableCell>
                      <TableCell className="font-medium whitespace-normal">{r.item?.name}</TableCell>
                      <TableCell>{warehouseName(r.warehouse)}</TableCell>
                      <TableCell className="text-right tabular-nums">{fmt(wholeNumber(r.quantity))}</TableCell>
                      <TableCell>{unitOf(r) ?? "Not approved"}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </div>
            <p className="text-muted-foreground text-xs">
              {rows.length} receipts. Quantities in different units are not added together, so there is no combined total.
            </p>
          </div>
        ) : (
          <div className="space-y-3">
            <div className="hidden grid-cols-[1.6fr_1.2fr_7rem_6rem_2.25rem] gap-2 px-1 text-xs font-medium text-muted-foreground md:grid">
              <span>Product</span>
              <span>Warehouse</span>
              <span>Quantity</span>
              <span>Unit</span>
              <span />
            </div>
            {rows.map((r, n) => {
              const error = rowError(n)
              return (
                <div key={r.id} className={`space-y-1 rounded-md border p-2 ${error ? "border-destructive/60" : ""}`} aria-label={`Row ${n + 1}`}>
                  <div className="grid gap-2 md:grid-cols-[1.6fr_1.2fr_7rem_6rem_2.25rem] md:items-center">
                    <Button type="button" variant="outline" className="h-9 justify-start truncate" onClick={() => setPicking(r.id)}>
                      {r.item ? r.item.name : "Search product or SKU…"}
                    </Button>
                    <WarehouseSelect activeOnly value={r.warehouse} onChange={(v) => edit(r.id, { warehouse: v })} />
                    <Input
                      type="number"
                      min={1}
                      step={1}
                      inputMode="numeric"
                      placeholder="Quantity"
                      aria-label={`Quantity for row ${n + 1}`}
                      value={r.quantity}
                      onChange={(e) => edit(r.id, { quantity: e.target.value })}
                    />
                    <span className="text-muted-foreground text-sm" aria-label={`Unit for row ${n + 1}`}>
                      {!r.item ? "—" : units.isLoading ? "…" : (unitOf(r) ?? "Not approved")}
                    </span>
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon"
                      aria-label={`Remove row ${n + 1}`}
                      disabled={rows.length === 1}
                      onClick={() => {
                        setRows((all) => all.filter((x) => x.id !== r.id))
                        setKey(newIdempotencyKey())
                        setRejected({})
                      }}
                    >
                      <Trash2 className="size-4" />
                    </Button>
                  </div>
                  {error && (
                    <p role="alert" className="text-destructive text-xs">
                      Row {n + 1}: {error}
                    </p>
                  )}
                </div>
              )
            })}
            <Button type="button" variant="outline" onClick={() => setRows((all) => [...all, blankRow()])}>
              <Plus className="size-4" /> Add row
            </Button>
            <div className="grid gap-3 sm:grid-cols-2">
              <div className="space-y-1">
                <Label htmlFor="bulk-ref">Reference number (optional)</Label>
                <Input id="bulk-ref" value={reference} maxLength={120} onChange={(e) => setReference(e.target.value)} />
              </div>
              <div className="space-y-1">
                <Label htmlFor="bulk-notes">Notes (optional)</Label>
                <Textarea id="bulk-notes" rows={1} value={notes} onChange={(e) => setNotes(e.target.value)} />
              </div>
            </div>
          </div>
        )}

        <DialogFooter className="gap-2">
          {review ? (
            <>
              <Button variant="outline" disabled={bulk.isPending} onClick={() => setReview(false)}>Back to edit</Button>
              <Button disabled={bulk.isPending} onClick={save}>{bulk.isPending ? "Saving…" : `Confirm and save ${rows.length} entries`}</Button>
            </>
          ) : (
            <>
              <span className="text-muted-foreground mr-auto self-center text-xs">
                {rows.length} row{rows.length === 1 ? "" : "s"} · {fmt(total)} units entered
              </span>
              <Button
                onClick={() => {
                  setShowErrors(true)
                  if (valid) setReview(true)
                }}
              >
                Review
              </Button>
            </>
          )}
        </DialogFooter>

        <ItemPickerDialog
          open={picking !== null}
          onOpenChange={(o) => !o && setPicking(null)}
          kinds={["finished", "packaging"]}
          onPick={(item) => {
            if (picking) edit(picking, { item })
          }}
        />
      </DialogContent>
    </Dialog>
  )
}
