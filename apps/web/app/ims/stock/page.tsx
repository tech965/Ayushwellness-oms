"use client"

import * as React from "react"
import { Plus, Trash2, X } from "lucide-react"
import { toast } from "sonner"

import {
  fmt,
  ItemPickerDialog,
  Pager,
  SimpleSelect,
  StockBadge,
  UnitBadge,
  useDebounced,
  WarehouseBadge,
  WarehouseSelect,
} from "@/components/ims/common"
import { AddProductDialog } from "@/components/ims/add-product-dialog"
import { RemoveProductDialog } from "@/components/ims/remove-product-dialog"
import { PageHeader } from "@/components/shared/page-header"
import { QueryStates } from "@/components/shared/query-states"
import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Table, TableBody, TableCell, TableFooter, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { Textarea } from "@/components/ui/textarea"
import { AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle } from "@/components/ui/alert-dialog"
import { getApiErrorMessage } from "@/lib/api-client"
import { useAuth } from "@/lib/auth-context"
import { newIdempotencyKey, useAdjust, useCategoryOptions, useStock, useStockInward, useUpdateItem } from "@/services/ims"
import type { ImsItem } from "@/types/ims"

interface StockRow {
  key: string // idempotency key: retrying a row can never record it twice
  item: ImsItem
  quantity: string
  error?: string
}

const wholeNumber = (v: string) => (/^\d+$/.test(v) ? Number(v) : 0)

/** Why stock is taken out. Each maps to an adjustment type the server always
 * treats as an outgoing movement, so it can only ever reduce stock. */
const REMOVE_REASONS = [
  { value: "damaged", label: "Damaged" },
  { value: "missing", label: "Missing / lost" },
  { value: "decrease", label: "Count correction (reduce)" },
] as const
type Mode = "add" | "remove"

/** Add stock for one or many products in the catalogue at once -- picking an
 * item resolves (and, if needed, creates) its IMS identity row before the
 * stock-in call, so a product that has never been touched by the IMS is still
 * eligible. Each row is saved as its own stock receipt; saved rows leave the
 * list and failed ones stay for a retry. */
function AddStockDialog({ onClose }: { onClose: () => void }) {
  const inward = useStockInward()
  const adjust = useAdjust()
  const [mode, setMode] = React.useState<Mode>("add")
  const [removeReason, setRemoveReason] = React.useState<string>("")
  const removing = mode === "remove"
  const [rows, setRows] = React.useState<StockRow[]>([])
  const [pick, setPick] = React.useState(false)
  const [wh, setWh] = React.useState<string>()
  const [reference, setReference] = React.useState("")
  const [notes, setNotes] = React.useState("")
  const [saving, setSaving] = React.useState(false)
  const [attempted, setAttempted] = React.useState(false)
  const invalid = !wh || !rows.length || rows.some((r) => wholeNumber(r.quantity) <= 0) || (removing && !removeReason) || saving

  function addItem(item: ImsItem) {
    if (rows.some((r) => r.item.id === item.id)) {
      toast.error(`${item.name} is already in the list.`)
      return
    }
    setRows((all) => [...all, { key: newIdempotencyKey(), item, quantity: "" }])
  }

  const change = (key: string, quantity: string) => setRows((all) => all.map((r) => (r.key === key ? { ...r, quantity } : r)))

  async function save() {
    setSaving(true)
    setAttempted(true)
    const combinedNotes = [reference.trim() ? `Ref: ${reference.trim()}` : null, notes.trim() || null].filter(Boolean).join(" — ")
    const failed: StockRow[] = []
    const saved: string[] = []
    // One at a time, so a failure is tied to its row.
    for (const row of rows) {
      try {
        const a = removing
          ? await adjust.mutateAsync({
              idempotency_key: row.key,
              warehouse_id: wh,
              item_id: row.item.id,
              adjustment_type: removeReason,
              quantity: wholeNumber(row.quantity),
              reason: REMOVE_REASONS.find((r) => r.value === removeReason)?.label ?? "Stock removed",
              notes: combinedNotes || null,
            })
          : await inward.mutateAsync({
              idempotency_key: row.key,
              warehouse_id: wh,
              item_id: row.item.id,
              quantity: wholeNumber(row.quantity),
              reason: "Stock received",
              notes: combinedNotes || null,
            })
        saved.push(a.reference_no)
      } catch (e) {
        failed.push({ ...row, error: getApiErrorMessage(e) })
      }
    }
    setSaving(false)
    setRows(failed)
    if (saved.length) {
      const done = removing ? "removed" : "added"
      toast.success(saved.length === 1 ? `Stock ${done} (${saved[0]}).` : `Stock ${done} for ${saved.length} products.`)
    }
    if (failed.length) toast.error(`${failed.length} of ${rows.length} could not be saved.`)
    else onClose()
  }

  return (
    <Dialog open onOpenChange={(o) => !o && !saving && onClose()}>
      <DialogContent className="max-h-[90vh] overflow-y-auto sm:max-w-xl">
        <DialogHeader>
          <DialogTitle>{removing ? "Remove stock" : "Add stock"}</DialogTitle>
          <DialogDescription>
            {removing
              ? "Take stock out for one or many products (damaged, missing or a count correction). It can never go below zero, and every removal is recorded."
              : "Record stock receipts for one or many products. Every addition is recorded."}
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-3">
          {/* Fixed after a save attempt: a retry repeats the same entries. */}
          <div role="radiogroup" aria-label="Stock action" className="grid grid-cols-2 gap-1 rounded-md border p-1">
            {(["add", "remove"] as const).map((m) => (
              <Button
                key={m}
                type="button"
                role="radio"
                aria-checked={mode === m}
                size="sm"
                variant={mode === m ? "default" : "ghost"}
                disabled={saving || attempted}
                onClick={() => setMode(m)}
              >
                {m === "add" ? "Add stock" : "Remove stock"}
              </Button>
            ))}
          </div>
          <div className="space-y-1">
            <Label>Warehouse / location</Label>
            {/* Fixed after a save attempt: a retry repeats the same receipt. */}
            {attempted ? (
              <p className="text-muted-foreground text-sm">Same warehouse as the first attempt.</p>
            ) : (
              <WarehouseSelect activeOnly value={wh} onChange={setWh} />
            )}
          </div>
          <div className="space-y-2">
            <Label>Products</Label>
            {rows.map((r) => (
              <div key={r.key} className="space-y-1 rounded-md border p-2">
                <div className="flex items-center gap-2">
                  <span className="min-w-0 flex-1 text-sm font-medium">
                    {r.item.name}
                    {r.item.sku ? ` (${r.item.sku})` : ""}
                  </span>
                  <Input
                    type="number"
                    min={1}
                    step={1}
                    inputMode="numeric"
                    className="w-28"
                    placeholder="Quantity"
                    aria-label={`Quantity for ${r.item.name}`}
                    value={r.quantity}
                    disabled={saving || Boolean(r.error)}
                    onChange={(e) => change(r.key, e.target.value)}
                  />
                  <Button type="button" variant="ghost" size="icon" aria-label={`Remove ${r.item.name}`} disabled={saving} onClick={() => setRows((all) => all.filter((x) => x.key !== r.key))}>
                    <X className="size-4" />
                  </Button>
                </div>
                {r.error && (
                  <p role="alert" className="text-destructive text-xs">
                    {r.error} Save again to retry. Before removing and re-adding it, check the stock shown.
                  </p>
                )}
              </div>
            ))}
            <Button type="button" variant="outline" className="w-full justify-start" disabled={saving} onClick={() => setPick(true)}>
              <Plus className="size-4" /> {rows.length ? "Add another product" : "Search product or SKU…"}
            </Button>
          </div>
          {removing && (
            <div className="space-y-1">
              <Label htmlFor="remove-stock-reason">Reason</Label>
              <select
                id="remove-stock-reason"
                className="border-input bg-background h-9 w-full rounded-md border px-3 text-sm"
                value={removeReason}
                disabled={saving || attempted}
                onChange={(e) => setRemoveReason(e.target.value)}
              >
                <option value="">Select a reason…</option>
                {REMOVE_REASONS.map((r) => (
                  <option key={r.value} value={r.value}>
                    {r.label}
                  </option>
                ))}
              </select>
            </div>
          )}
          <div className="space-y-1">
            <Label htmlFor="add-stock-ref">Reference number (optional)</Label>
            <Input id="add-stock-ref" value={reference} onChange={(e) => setReference(e.target.value)} maxLength={120} />
          </div>
          <div className="space-y-1">
            <Label htmlFor="add-stock-notes">Notes (optional)</Label>
            <Textarea id="add-stock-notes" value={notes} onChange={(e) => setNotes(e.target.value)} />
          </div>
        </div>
        <DialogFooter>
          <Button disabled={invalid} onClick={save}>
            {saving
              ? "Saving…"
              : removing
                ? rows.length > 1
                  ? `Remove stock for ${rows.length} products`
                  : "Remove stock"
                : rows.length > 1
                  ? `Save ${rows.length} stock entries`
                  : "Save stock entry"}
          </Button>
        </DialogFooter>
        <ItemPickerDialog open={pick} onOpenChange={setPick} onPick={addItem} warehouseId={wh} kinds={["finished"]} />
      </DialogContent>
    </Dialog>
  )
}

// Lazy initializers (not `useSearchParams`, which would force this
// otherwise-static page into a Suspense boundary) -- only needs to read
// the URL once, on first mount, so the Dashboard's category/warehouse
// cards can land directly on the matching filter.
function urlParam(name: string): string | undefined {
  return typeof window !== "undefined" ? new URLSearchParams(window.location.search).get(name) ?? undefined : undefined
}

export default function ImsStockPage() {
  const { hasPermission } = useAuth()
  const [q, setQ] = React.useState("")
  const [warehouse, setWarehouse] = React.useState<string | undefined>(() => urlParam("warehouse_id"))
  const [kind, setKind] = React.useState<string>()
  const [category, setCategory] = React.useState<string | undefined>(() => urlParam("category"))
  const [status, setStatus] = React.useState<string>()
  const [includeInactive, setIncludeInactive] = React.useState(false)
  const [page, setPage] = React.useState(1)
  const [addOpen, setAddOpen] = React.useState(false)
  const [productOpen, setProductOpen] = React.useState(false)
  const [removeOpen, setRemoveOpen] = React.useState(false)
  const [toggle, setToggle] = React.useState<{ id: string; name: string; is_active: boolean } | null>(null)
  const updateItem = useUpdateItem()
  const dq = useDebounced(q)
  const reset = () => setPage(1)
  const query = useStock({ q: dq, warehouse_id: warehouse, kind, category, status, include_inactive: includeInactive, page, page_size: 25 })
  const cats = useCategoryOptions()

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <PageHeader title="Stock Overview" description="Current stock per item and warehouse." />
        <div className="flex flex-wrap gap-2">
          {hasPermission("ims.manage") && (
            <Button variant="outline" onClick={() => setProductOpen(true)}>
              <Plus className="size-4" /> Add product
            </Button>
          )}
          {hasPermission("ims.manage") && (
            <Button variant="outline" onClick={() => setRemoveOpen(true)}>
              <Trash2 className="size-4" /> Remove product
            </Button>
          )}
          {hasPermission("ims.stock.write") && <Button onClick={() => setAddOpen(true)}>Add / Remove stock</Button>}
        </div>
      </div>
      <div className="flex flex-wrap items-center gap-3">
        <Input className="w-64" placeholder="Search product…" value={q} onChange={(e) => { setQ(e.target.value); reset() }} />
        <div className="w-52">
          <WarehouseSelect includeAll value={warehouse} onChange={(v) => { setWarehouse(v); reset() }} />
        </div>
        <div className="w-44">
          <SimpleSelect allLabel="All types" value={kind} onChange={(v) => { setKind(v); reset() }} options={[{ label: "Finished goods", value: "finished" }, { label: "Packaging", value: "packaging" }]} />
        </div>
        <div className="w-44">
          <SimpleSelect allLabel="All categories" value={category} onChange={(v) => { setCategory(v); reset() }} options={(cats.data ?? []).map((c) => ({ label: c, value: c }))} />
        </div>
        <div className="w-40">
          <SimpleSelect allLabel="Any status" value={status} onChange={(v) => { setStatus(v); reset() }} options={[{ label: "In stock", value: "in_stock" }, { label: "Low stock", value: "low_stock" }, { label: "Out of stock", value: "out_of_stock" }]} />
        </div>
        <label className="text-muted-foreground flex items-center gap-1.5 text-sm">
          <input type="checkbox" checked={includeInactive} onChange={(e) => { setIncludeInactive(e.target.checked); reset() }} />
          Include inactive
        </label>
      </div>
      <QueryStates isLoading={query.isLoading} isError={query.isError} error={query.error} data={query.data} onRetry={() => query.refetch()} isEmpty={(d) => d.items.length === 0} emptyTitle="No stock items" emptyDescription="Items appear here once stock is recorded (opening balance, inward, return or adjustment).">
        {(d) => (
          <div className="space-y-3">
            <div className="overflow-x-auto rounded-md border bg-card">
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Item</TableHead>
                    <TableHead>Unit</TableHead>
                    {d.warehouses.map((w) => (
                      <TableHead key={w.id} className="text-right">
                        <WarehouseBadge code={w.code} name={w.name} />
                      </TableHead>
                    ))}
                    <TableHead className="text-right">Total</TableHead>
                    <TableHead>Status</TableHead>
                    {hasPermission("ims.manage") && <TableHead />}
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {d.items.map((r) => (
                    <TableRow key={r.id} className={r.is_active ? undefined : "opacity-60"}>
                      <TableCell className="font-medium">
                        {r.name} {!r.is_active && <span className="text-muted-foreground text-xs">(inactive)</span>}
                      </TableCell>
                      <TableCell>
                        <UnitBadge item={r} />
                      </TableCell>
                      {d.warehouses.map((w) => (
                        <TableCell key={w.id} className="text-right tabular-nums">
                          {fmt(r.by_warehouse[w.id] ?? 0)}
                        </TableCell>
                      ))}
                      <TableCell className="text-right font-semibold tabular-nums">{fmt(r.total)}</TableCell>
                      <TableCell>
                        <StockBadge status={r.status} />
                      </TableCell>
                      {hasPermission("ims.manage") && (
                        <TableCell className="text-right">
                          <Button size="sm" variant="outline" aria-label={`${r.is_active ? "Remove" : "Restore"} ${r.name}`} onClick={() => setToggle({ id: r.id, name: r.name, is_active: r.is_active })}>
                            {r.is_active ? "Remove" : "Restore"}
                          </Button>
                        </TableCell>
                      )}
                    </TableRow>
                  ))}
                </TableBody>
                {category && (
                  <TableFooter>
                    <TableRow>
                      <TableCell className="font-semibold" colSpan={2}>
                        {category} total
                      </TableCell>
                      {d.warehouses.map((w) => (
                        <TableCell key={w.id} className="text-right font-semibold tabular-nums">
                          {fmt(d.totals.by_warehouse[w.id] ?? 0)}
                        </TableCell>
                      ))}
                      <TableCell className="text-right font-semibold tabular-nums">{fmt(d.totals.total)}</TableCell>
                      <TableCell />
                      {hasPermission("ims.manage") && <TableCell />}
                    </TableRow>
                  </TableFooter>
                )}
              </Table>
            </div>
            <Pager page={page} pageSize={d.page_size} total={d.total_items} onPage={setPage} />
            {(d.excluded_bundle_stock?.total ?? 0) > 0 && (
              <p className="text-muted-foreground text-xs" aria-label="Bundle stock not listed">
                Not listed above: {fmt(d.excluded_bundle_stock!.total)} units recorded on bundle or kit records (
                {d.warehouses
                  .filter((w) => (d.excluded_bundle_stock!.by_warehouse[w.id] ?? 0) > 0)
                  .map((w) => `${w.code}: ${fmt(d.excluded_bundle_stock!.by_warehouse[w.id])}`)
                  .join(", ")}
                ). Bundles are not stocked products; this stock is in the ledger and needs a decision.
              </p>
            )}
          </div>
        )}
      </QueryStates>
      {addOpen && <AddStockDialog onClose={() => setAddOpen(false)} />}
      <AlertDialog open={toggle !== null} onOpenChange={(o) => !o && setToggle(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{toggle?.is_active ? "Remove" : "Restore"} {toggle?.name}?</AlertDialogTitle>
            <AlertDialogDescription>
              {toggle?.is_active
                ? "It is hidden from the stock list and no new stock can be added. Its stock history is kept, and you can restore it at any time."
                : "It returns to the stock list and new stock can be added again."}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction
              onClick={() => {
                if (!toggle) return
                updateItem.mutate(
                  { id: toggle.id, is_active: !toggle.is_active },
                  {
                    onSuccess: () => toast.success(`${toggle.name} ${toggle.is_active ? "removed" : "restored"}.`),
                    onError: (e) => toast.error(getApiErrorMessage(e)),
                  }
                )
                setToggle(null)
              }}
            >
              {toggle?.is_active ? "Remove" : "Restore"}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
      {productOpen && <AddProductDialog onClose={() => setProductOpen(false)} />}
      {removeOpen && <RemoveProductDialog onClose={() => setRemoveOpen(false)} />}
    </div>
  )
}
