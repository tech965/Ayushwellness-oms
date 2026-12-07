"use client"

import * as React from "react"
import Link from "next/link"
import { Download, Plus } from "lucide-react"
import { toast } from "sonner"

import {
  ConfirmDialog,
  ErrorNote,
  fmt,
  ItemPickerDialog,
  LedgerShipmentCell,
  Pager,
  parseQty,
  SimpleSelect,
  UnitBadge,
  useDebounced,
  WarehouseBadge,
  WarehouseSelect,
} from "@/components/ims/common"
import { PageHeader } from "@/components/shared/page-header"
import { Badge } from "@/components/ui/badge"
import { QueryStates } from "@/components/shared/query-states"
import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { getApiErrorMessage } from "@/lib/api-client"
import { useAuth } from "@/lib/auth-context"
import { formatDateTime } from "@/lib/format"
import {
  downloadHistoryExport,
  newIdempotencyKey,
  useAdjust,
  useLedger,
  useLedgerItemSummary,
  useLedgerSummary,
  useStockInward,
  useTransfers,
} from "@/services/ims"
import { MOVEMENT_LABELS, type ImsItem, type WarehouseDateTotals } from "@/types/ims"

const QUICK_MOVEMENT_TYPES = [
  { value: "inward", label: "Stock inward" },
  { value: "increase", label: "Adjustment (+)" },
  { value: "decrease", label: "Adjustment (−)" },
  { value: "damaged", label: "Damaged" },
  { value: "missing", label: "Missing" },
] as const

/** One combined "Add inventory" action for the history page: type (matching
 * the Type column's own labels), item, warehouse and quantity -- the date is
 * never entered, it is always "now" (the ledger always stamps occurred_at
 * itself; see IMSService.stock_in/adjust), exactly like every other IMS
 * write path. Transfers and opening balances need extra context (a second
 * warehouse, an as-of date for virgin stock) so they stay on their own
 * dedicated pages instead of being folded in here. */
function AddInventoryDialog({ onClose }: { onClose: () => void }) {
  const inward = useStockInward()
  const adjust = useAdjust()
  const pending = inward.isPending || adjust.isPending
  const [type, setType] = React.useState<(typeof QUICK_MOVEMENT_TYPES)[number]["value"]>()
  const [item, setItem] = React.useState<ImsItem | null>(null)
  const [pick, setPick] = React.useState(false)
  const [wh, setWh] = React.useState<string>()
  const [qty, setQty] = React.useState("")
  const [reason, setReason] = React.useState("")
  const [confirm, setConfirm] = React.useState(false)
  const [key, setKey] = React.useState(newIdempotencyKey)
  const [error, setError] = React.useState<unknown>(null)

  const n = parseQty(qty)
  const needsReason = type !== "inward"
  const invalid = !type || !item || !wh || n === null || pending

  function submit() {
    const onSettled = {
      onSuccess: (a: { reference_no: string }) => {
        toast.success(`${a.reference_no} recorded — stock updated immediately.`)
        setKey(newIdempotencyKey())
        onClose()
      },
      onError: (e: unknown) => {
        setConfirm(false)
        setError(e)
      },
    }
    if (type === "inward") {
      inward.mutate(
        { idempotency_key: key, warehouse_id: wh, item_id: item?.id, quantity: n, reason: "Stock received", notes: reason.trim() || null },
        onSettled
      )
    } else {
      const direction = type === "increase" ? "in" : "out"
      adjust.mutate(
        { idempotency_key: key, warehouse_id: wh, item_id: item?.id, adjustment_type: type, direction, quantity: n, reason: reason.trim() },
        onSettled
      )
    }
  }

  return (
    <Dialog open onOpenChange={(o) => !o && onClose()}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Add inventory</DialogTitle>
          <DialogDescription>Date and time are recorded automatically; every entry is kept in the history below.</DialogDescription>
        </DialogHeader>
        <div className="min-w-0 space-y-3">
          <div className="space-y-1">
            <Label>Type</Label>
            <SimpleSelect value={type} onChange={(v) => setType(v as typeof type)} placeholder="Select type" options={QUICK_MOVEMENT_TYPES.map((t) => ({ label: t.label, value: t.value }))} />
          </div>
          <div className="space-y-1">
            <Label>Item</Label>
            <Button type="button" variant="outline" className="w-full min-w-0 justify-start" onClick={() => setPick(true)} title={item?.name}>
              <span className="truncate">{item ? item.name : "Search product or packaging…"}</span>
            </Button>
          </div>
          <div className="space-y-1">
            <Label>Warehouse</Label>
            <WarehouseSelect activeOnly value={wh} onChange={setWh} />
          </div>
          <div className="space-y-1">
            <Label htmlFor="qinv-qty">Quantity</Label>
            <Input id="qinv-qty" type="number" min={1} step={1} value={qty} onChange={(e) => setQty(e.target.value)} />
          </div>
          {needsReason && (
            <div className="space-y-1">
              <Label htmlFor="qinv-reason">Reason</Label>
              <Input id="qinv-reason" value={reason} onChange={(e) => setReason(e.target.value)} maxLength={500} />
            </div>
          )}
          <ErrorNote error={error} />
        </div>
        <DialogFooter>
          <Button disabled={invalid} onClick={() => setConfirm(true)}>
            Review & save
          </Button>
        </DialogFooter>
        <ItemPickerDialog open={pick} onOpenChange={setPick} warehouseId={wh} onPick={setItem} />
        <ConfirmDialog
          open={confirm}
          onOpenChange={setConfirm}
          title="Confirm inventory entry"
          confirmLabel="Save"
          pending={pending}
          onConfirm={submit}
          description={
            <p>
              {type === "inward" || type === "increase" ? "Add" : "Remove"} <strong>{fmt(n)}</strong> × {item?.name} at this warehouse. This cannot be edited afterwards.
            </p>
          }
        />
      </DialogContent>
    </Dialog>
  )
}

/** The Stock Transfers list, repeated inside History with each side's effect:
 * the quantity is deducted from the source warehouse and added to the
 * destination. Company-wide stock is unchanged, which is why the all-warehouse
 * closing figures above do not move. */
function TransferHistory({ params, warehouseId }: { params: Record<string, string | undefined>; warehouseId?: string }) {
  const [page, setPage] = React.useState(1)
  const filterKey = JSON.stringify(params)
  const [seenKey, setSeenKey] = React.useState(filterKey)
  if (seenKey !== filterKey) {
    setSeenKey(filterKey)
    setPage(1)
  }
  const query = useTransfers({ ...params, page, page_size: 10 })

  return (
    <section className="space-y-2">
      <div>
        <h2 className="text-sm font-semibold">Stock transfers</h2>
        <p className="text-muted-foreground text-xs">
          Each transfer is deducted (−) from the source warehouse and added (+) to the destination. Stock only changes location, so the total across all warehouses stays the same.
        </p>
      </div>
      <QueryStates isLoading={query.isLoading} isError={query.isError} error={query.error} data={query.data} onRetry={() => query.refetch()} isEmpty={(d) => d.items.length === 0} emptyTitle="No transfers for these filters">
        {(d) => (
          <div className="space-y-3">
            <div className="bg-card overflow-x-auto rounded-md border">
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Date</TableHead>
                    <TableHead>Reference</TableHead>
                    <TableHead>Product</TableHead>
                    <TableHead>Deducted from</TableHead>
                    <TableHead>Added to</TableHead>
                    <TableHead>User</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {d.items.flatMap((t) =>
                    t.lines.map((l) => (
                      <TableRow key={`${t.id}-${l.item.id}`}>
                        <TableCell className="whitespace-nowrap">{formatDateTime(t.created_at)}</TableCell>
                        <TableCell className="font-mono text-xs">{t.reference_no}</TableCell>
                        <TableCell>{l.item.name}</TableCell>
                        {[
                          { side: t.source, sign: "−", color: "text-red-600" },
                          { side: t.destination, sign: "+", color: "text-emerald-600" },
                        ].map(({ side, sign, color }) => (
                          <TableCell key={sign} className={warehouseId && side.id !== warehouseId ? "opacity-50" : undefined}>
                            <div className="flex items-center gap-2">
                              <WarehouseBadge code={side.code} />
                              <span className={`font-medium tabular-nums ${color}`}>
                                {sign}
                                {fmt(l.quantity)}
                              </span>
                            </div>
                          </TableCell>
                        ))}
                        <TableCell>{t.created_by ?? "—"}</TableCell>
                      </TableRow>
                    ))
                  )}
                </TableBody>
              </Table>
            </div>
            <Pager page={page} pageSize={d.page_size} total={d.total_items} onPage={setPage} />
          </div>
        )}
      </QueryStates>
    </section>
  )
}

function WarehouseSummaryCard({
  title,
  code,
  totals,
  highlight = false,
}: {
  title: string
  code?: string
  totals: WarehouseDateTotals
  highlight?: boolean
}) {
  return (
    <div className={`bg-card space-y-2 rounded-md border p-3 ${highlight ? "border-primary/40" : ""}`}>
      <div className="flex items-center justify-between">
        <span className="text-sm font-semibold">{title}</span>
        {code && <WarehouseBadge code={code} />}
      </div>
      <div className="grid grid-cols-4 gap-2 text-center">
        <div>
          <div className="text-muted-foreground text-[0.65rem] uppercase">Opening</div>
          <div className="tabular-nums font-medium">{fmt(totals.opening)}</div>
        </div>
        <div>
          <div className="text-muted-foreground text-[0.65rem] uppercase">Inward</div>
          <div className="text-emerald-600 tabular-nums font-medium">+{fmt(totals.inward)}</div>
        </div>
        <div>
          <div className="text-muted-foreground text-[0.65rem] uppercase">Outward</div>
          <div className="text-red-600 tabular-nums font-medium">−{fmt(totals.outward)}</div>
        </div>
        <div>
          <div className="text-muted-foreground text-[0.65rem] uppercase">Closing</div>
          <div className="tabular-nums font-semibold">{fmt(totals.closing)}</div>
        </div>
      </div>
      <div className="text-muted-foreground flex justify-between border-t pt-1 text-xs tabular-nums">
        <span>Transfers in +{fmt(totals.transfer_in ?? 0)}</span>
        <span>Transfers out −{fmt(totals.transfer_out ?? 0)}</span>
      </div>
    </div>
  )
}

export default function ImsHistoryPage() {
  const { hasPermission } = useAuth()
  const [q, setQ] = React.useState("")
  const [wh, setWh] = React.useState<string>()
  const [type, setType] = React.useState<string>()
  const [ref, setRef] = React.useState("")
  const [from, setFrom] = React.useState("")
  const [to, setTo] = React.useState("")
  const [page, setPage] = React.useState(1)
  const [itemPage, setItemPage] = React.useState(1)
  const [view, setView] = React.useState("products")
  const [downloading, setDownloading] = React.useState(false)
  const [adding, setAdding] = React.useState(false)
  const dq = useDebounced(q)
  const dref = useDebounced(ref)
  const reset = () => {
    setPage(1)
    setItemPage(1)
  }

  const ledgerParams = { q: dq, warehouse_id: wh, movement_type: type, reference_no: dref, date_from: from, date_to: to }
  const query = useLedger({ ...ledgerParams, page, page_size: 25 })
  const summary = useLedgerSummary({ q: dq, movement_type: type, reference_no: dref, date_from: from, date_to: to })
  const itemSummary = useLedgerItemSummary(
    { ...ledgerParams, page: itemPage, page_size: 25 },
    view === "products"
  )

  return (
    <div className="space-y-4">
      <PageHeader
        title="Inventory History"
        description="Warehouse-wise stock position and the append-only ledger behind it. Entries cannot be edited or deleted. Courier deductions and restorations are marked Courier under Detailed movements."
        actions={
          <div className="flex gap-2">
            <Button variant="outline" asChild>
              <Link href="/ims/shipment-stock">Courier stock automation</Link>
            </Button>
            {hasPermission("ims.stock.write") && (
              <Button onClick={() => setAdding(true)}>
                <Plus className="size-4" /> Add inventory
              </Button>
            )}
            <Button
              variant="outline"
              disabled={downloading}
              onClick={async () => {
                setDownloading(true)
                try {
                  await downloadHistoryExport({ ...ledgerParams })
                } catch (e) {
                  toast.error(getApiErrorMessage(e))
                } finally {
                  setDownloading(false)
                }
              }}
            >
              <Download className="size-4" /> Export Excel
            </Button>
          </div>
        }
      />
      {adding && <AddInventoryDialog onClose={() => setAdding(false)} />}
      <div className="flex flex-wrap gap-3">
        <Input
          className="w-72"
          aria-label="Search inventory history"
          placeholder="Product, SKU, order, AWB or reference"
          title="Matches product name, SKU, order number, AWB number or courier/movement reference"
          value={q}
          onChange={(e) => { setQ(e.target.value); reset() }}
        />
        <div className="w-52">
          <WarehouseSelect includeAll value={wh} onChange={(v) => { setWh(v); reset() }} />
        </div>
        <div className="w-48">
          <SimpleSelect allLabel="All movement types" value={type} onChange={(v) => { setType(v); if (v?.startsWith("shipment_")) setView("movements"); reset() }} options={Object.entries(MOVEMENT_LABELS).map(([value, label]) => ({ value, label }))} />
        </div>
        <Input className="w-52" placeholder="Reference no." value={ref} onChange={(e) => { setRef(e.target.value); reset() }} />
        <Input type="date" className="w-40" aria-label="From date" value={from} onChange={(e) => { setFrom(e.target.value); reset() }} />
        <Input type="date" className="w-40" aria-label="To date" value={to} onChange={(e) => { setTo(e.target.value); reset() }} />
      </div>

      <QueryStates isLoading={summary.isLoading} isError={summary.isError} error={summary.error} data={summary.data} onRetry={() => summary.refetch()}>
        {(s) => (
          <div className="space-y-2">
            <p className="text-muted-foreground text-xs">
              {s.date_from} to {s.date_to} (IST) — opening stock is the ledger-derived balance immediately before this range, never today&apos;s balance.
            </p>
            <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
              <WarehouseSummaryCard title="All Warehouses" totals={s.all_warehouses} highlight />
              {s.warehouses.map((row) => (
                <WarehouseSummaryCard
                  key={row.warehouse.id}
                  title={row.warehouse.name ?? row.warehouse.code ?? "Warehouse"}
                  code={row.warehouse.code ?? undefined}
                  totals={row}
                />
              ))}
            </div>
          </div>
        )}
      </QueryStates>

      <Tabs value={view} onValueChange={(v) => { setView(v); reset() }}>
        <TabsList>
          <TabsTrigger value="products">Product-wise ({wh ? "selected warehouse" : "all warehouses"})</TabsTrigger>
          <TabsTrigger value="movements">Detailed movements</TabsTrigger>
        </TabsList>
      </Tabs>

      {view === "products" && (!type || type.startsWith("transfer_")) && (
        <TransferHistory
          params={{ warehouse_id: wh, q: dref || dq, date_from: from, date_to: to }}
          warehouseId={wh}
        />
      )}

      {view === "movements" ? (
        <QueryStates isLoading={query.isLoading} isError={query.isError} error={query.error} data={query.data} onRetry={() => query.refetch()} isEmpty={(d) => d.items.length === 0} emptyTitle="No movements found">
          {(d) => (
            <div className="space-y-3">
              <div className="bg-card overflow-x-auto rounded-md border">
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>Date</TableHead>
                      <TableHead>Type</TableHead>
                      <TableHead>Item</TableHead>
                      <TableHead>Warehouse</TableHead>
                      <TableHead className="text-right">Added</TableHead>
                      <TableHead className="text-right">Removed</TableHead>
                      <TableHead>Reference</TableHead>
                      <TableHead>Order / AWB</TableHead>
                      <TableHead>User</TableHead>
                      <TableHead>Remarks</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {d.items.map((m) => (
                      <TableRow key={m.id}>
                        <TableCell className="whitespace-nowrap">{formatDateTime(m.occurred_at)}</TableCell>
                        <TableCell>
                          {m.shipment?.reconciliation && "RTO return reconciliation · "}
                          {MOVEMENT_LABELS[m.movement_type] ?? m.movement_type}
                          {m.shipment && (
                            <Badge variant="outline" className="ml-2">Courier</Badge>
                          )}
                        </TableCell>
                        <TableCell>
                          <div className="flex items-center gap-2">
                            {m.item.name} <UnitBadge item={m.item} />
                          </div>
                          {m.item.sku && <div className="text-muted-foreground font-mono text-xs">{m.item.sku}</div>}
                        </TableCell>
                        <TableCell>
                          <WarehouseBadge code={m.warehouse.code} />
                        </TableCell>
                        <TableCell className="text-right font-medium tabular-nums text-emerald-600">
                          {m.quantity_delta > 0 ? `+${fmt(m.quantity_delta)}` : "—"}
                        </TableCell>
                        <TableCell className="text-right font-medium tabular-nums text-red-600">
                          {m.quantity_delta < 0 ? `−${fmt(-m.quantity_delta)}` : "—"}
                        </TableCell>
                        <TableCell className="font-mono text-xs">{m.reference_no}</TableCell>
                        <TableCell>
                          <LedgerShipmentCell shipment={m.shipment} />
                        </TableCell>
                        <TableCell>
                          {m.movement_type === "shipment_out" ? (
                            <>
                              Automation
                              {m.actor && <div className="text-muted-foreground text-xs">Triggered by {m.actor}</div>}
                            </>
                          ) : (
                            (m.actor ?? "—")
                          )}
                        </TableCell>
                        <TableCell className="text-muted-foreground max-w-48 truncate text-xs" title={m.notes ?? undefined}>
                          {m.notes ?? "—"}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
              <Pager page={page} pageSize={d.page_size} total={d.total_items} onPage={setPage} />
            </div>
          )}
        </QueryStates>
      ) : (
        <QueryStates isLoading={itemSummary.isLoading} isError={itemSummary.isError} error={itemSummary.error} data={itemSummary.data} onRetry={() => itemSummary.refetch()} isEmpty={(d) => d.items.length === 0} emptyTitle="No stock activity for these filters">
          {(d) => (
            <div className="space-y-3">
              <div className="bg-card overflow-x-auto rounded-md border">
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>Product</TableHead>
                      <TableHead className="text-right">Opening</TableHead>
                      <TableHead className="text-right">Quantity in</TableHead>
                      <TableHead className="text-right">Quantity out</TableHead>
                      <TableHead className="text-right">Transfers in</TableHead>
                      <TableHead className="text-right">Transfers out</TableHead>
                      <TableHead className="text-right">Closing</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {d.items.map((row) => (
                      <TableRow key={row.item.id}>
                        <TableCell>
                          <div className="flex items-center gap-2">
                            {row.item.name} <UnitBadge item={row.item} />
                          </div>
                        </TableCell>
                        <TableCell className="text-right tabular-nums">{fmt(row.opening)}</TableCell>
                        <TableCell className="text-right tabular-nums text-emerald-600">+{fmt(row.inward)}</TableCell>
                        <TableCell className="text-right tabular-nums text-red-600">−{fmt(row.outward)}</TableCell>
                        <TableCell className="text-right tabular-nums">+{fmt(row.transfer_in ?? 0)}</TableCell>
                        <TableCell className="text-right tabular-nums">−{fmt(row.transfer_out ?? 0)}</TableCell>
                        <TableCell className="text-right font-medium tabular-nums">{fmt(row.closing)}</TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
              <Pager page={itemPage} pageSize={d.page_size} total={d.total_items} onPage={setItemPage} />
            </div>
          )}
        </QueryStates>
      )}
    </div>
  )
}
