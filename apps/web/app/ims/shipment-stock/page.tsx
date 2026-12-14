"use client"

import * as React from "react"
import { toast } from "sonner"

import {
  ConfirmDialog,
  ErrorNote,
  fmt,
  ItemPickerDialog,
  Pager,
  parseQty,
  SimpleSelect,
  useDebounced,
} from "@/components/ims/common"
import { PageHeader } from "@/components/shared/page-header"
import { QueryStates } from "@/components/shared/query-states"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { Textarea } from "@/components/ui/textarea"
import { useAuth } from "@/lib/auth-context"
import { formatDateTime } from "@/lib/format"
import {
  useApproveSkuRule,
  useConfirmContents,
  useConfirmReturn,
  useCourierAlerts,
  useCourierSetup,
  useHandleManually,
  useRetryShipment,
  useRevokeSkuRule,
  useApplyVerifiedTable,
  useVerifiedTable,
  useShipmentLookup,
  useShipmentStockDetail,
  useShipmentStockList,
  useSkuRules,
} from "@/services/ims-shipment-stock"
import { ActivityTab } from "./activity"
import { istDateKey } from "@/lib/ist-date"
import { CourierDayShipments } from "./courier-day"
import { InventoryHistory } from "./inventory-history"
import { SummaryBox } from "./overview"
import { RtoReturnsTab, RtoSection } from "./rto-returns"
import { WarehouseStockView } from "./warehouse-stock"
import type { ImsItem } from "@/types/ims"
import type { CourierAlert, SetupCheck, ShipmentStockDetail, ShipmentStockRow, SkuRule } from "@/types/ims-shipment-stock"

const STATUS_LABEL: Record<string, string> = {
  awaiting_trigger: "Waiting for courier pickup",
  blocked: "Blocked",
  needs_review: "Needs manual review",
  deducted: "Stock deducted",
  awaiting_return_verification: "Return awaiting verification",
  return_confirmed: "Return confirmed",
  cancelled: "Cancelled, no change",
  not_eligible: "Not eligible, no change",
}

const REASON_TEXT: Record<string, string> = {
  contents_unconfirmed: "Confirm what is in this parcel.",
  sku_not_approved: "These SKUs have no approved conversion.",
  insufficient_stock: "Warehouse 402 does not have enough stock. Nothing was deducted.",
  allocation_exceeds_order: "The confirmed quantities exceed what the order still has. Confirm them again.",
  order_changed_reconfirm_contents: "The order's items changed. Confirm the contents again.",
  mapped_item_inactive: "A mapped inventory item is inactive.",
  sku_deactivated: "These SKUs are deactivated in SKU Management.",
  conflicting_count_units: "The same product is mapped with two different counting units.",
  warehouse_402_unavailable: "Warehouse 402 is missing or inactive.",
  delivered_without_pickup:
    "Delivered, but no courier pickup scan was received. Nothing was deducted automatically.",
  unrecognised_courier_status:
    "The courier sent a status the system does not recognise. Nothing was deducted.",
  returned_without_deduction: "Returned without an earlier deduction. Check the physical stock by hand.",
  cancelled_after_deduction: "Cancelled after stock was deducted. Nothing was restored automatically.",
  cancelled_after_pickup: "Picked up and also cancelled. Nothing was deducted.",
  no_reliable_pickup_scan: "No pickup scan with a courier time proves it left after the start time.",
  too_close_to_start_time: "Picked up too close to the start time to be sure it was after it.",
  dispatched_before_start: "It left the warehouse before the start time.",
  created_before_activation:
    "The parcel existed before automation was activated. Handle its stock by hand.",
  handled_manually: "Staff handle this parcel's stock by hand. Automation will not touch it.",
  received_without_deduction:
    "Received back without a deduction. Automation will not touch it; see the receipt for its stock reconciliation.",
}

/** Nothing was entered for blank or non-whole input; "0" is a real answer. */
function parseCount(value: string): number | null {
  return /^\d+$/.test(value.trim()) ? Number(value) : null
}

function reasonDetail(row: ShipmentStockRow): string | null {
  const d = row.reason_detail
  if (!d) return null
  if (d.skus) return d.skus.join(", ")
  if (d.statuses) return d.statuses.join(", ")
  if (d.products)
    return d.products.map((p) => `${p.product}: needs ${p.required}, has ${p.available}`).join("; ")
  return d.product ?? null
}

function StatusBadge({ status }: { status: string | null }) {
  const attention = status === "blocked" || status === "needs_review" || status === "awaiting_return_verification"
  return (
    <Badge variant="outline" className={attention ? "border-amber-500 text-amber-700" : undefined}>
      {status ? (STATUS_LABEL[status] ?? status) : "Not tracked yet"}
    </Badge>
  )
}

function ContentsForm({ detail }: { detail: ShipmentStockDetail }) {
  const save = useConfirmContents(detail.shipment_id)
  const confirmed = Boolean(detail.contents_confirmed_at)
  const [values, setValues] = React.useState<Record<string, string>>(() =>
    Object.fromEntries(
      detail.order_items.map((i) => {
        const start = confirmed ? i.confirmed_quantity : i.suggested_quantity
        return [i.order_item_id, start ? String(start) : ""]
      })
    )
  )
  const [checked, setChecked] = React.useState(false)

  const entries = detail.order_items.map((item) => {
    const raw = values[item.order_item_id].trim()
    const quantity = raw === "" ? 0 : parseCount(raw)
    return { item, quantity }
  })
  const lines = entries
    .filter((e) => e.quantity !== null && e.quantity > 0)
    .map((e) => ({ order_item_id: e.item.order_item_id, quantity: e.quantity as number }))
  const problem = entries.some((e) => e.quantity === null)
    ? "Quantities must be whole numbers."
    : entries.some((e) => (e.quantity as number) > e.item.remaining_quantity)
      ? "A quantity is more than this order still has for that item."
      : lines.length === 0
        ? "Enter the quantity of at least one item."
        : null

  return (
    <section className="space-y-2">
      <h3 className="text-sm font-semibold">Parcel contents (units sold)</h3>
      <p className="text-muted-foreground text-xs">
        {detail.active_shipments_for_order > 1
          ? `This order has ${detail.active_shipments_for_order} shipments. Enter only what is in this AWB; leave other items blank.`
          : confirmed
            ? "These are the confirmed contents."
            : "Quantities are suggested from the order. Check them against the parcel before confirming."}
      </p>
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>Item</TableHead>
            <TableHead className="text-right">Ordered</TableHead>
            <TableHead className="text-right">On other AWBs</TableHead>
            <TableHead>Approved conversion</TableHead>
            <TableHead className="w-28">In this AWB</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {detail.order_items.map((item) => (
            <TableRow key={item.order_item_id}>
              <TableCell>
                <div>{item.product_name}</div>
                <div className="text-muted-foreground font-mono text-xs">{item.sku}</div>
              </TableCell>
              <TableCell className="text-right tabular-nums">{fmt(item.ordered_quantity)}</TableCell>
              <TableCell className="text-right tabular-nums">{fmt(item.confirmed_on_other_awbs)}</TableCell>
              <TableCell className="text-xs">
                {item.conversions.length ? (
                  item.conversions.map((c) => (
                    <div key={`${c.product}-${c.count_unit}`}>
                      1 sold = {c.units_per_sale} {c.count_unit} · {c.product}
                    </div>
                  ))
                ) : (
                  <span className="text-amber-700">Not approved: stock stays blocked</span>
                )}
              </TableCell>
              <TableCell>
                <Input
                  inputMode="numeric"
                  aria-label={`Quantity of ${item.sku} in this AWB`}
                  disabled={detail.contents_locked}
                  value={values[item.order_item_id]}
                  onChange={(e) => {
                    setValues({ ...values, [item.order_item_id]: e.target.value })
                    setChecked(false)
                  }}
                />
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      {detail.contents_locked ? (
        <p className="text-muted-foreground text-xs">
          Stock has been deducted, so contents are locked
          .
        </p>
      ) : (
        <>
          <Label className="flex items-center gap-2 text-sm font-normal">
            <Checkbox checked={checked} onCheckedChange={(v) => setChecked(v === true)} />I checked that these
            quantities are what is in this parcel.
          </Label>
          {problem && <p className="text-muted-foreground text-xs">{problem}</p>}
          <ErrorNote error={save.error} />
          <Button
            disabled={Boolean(problem) || !checked || save.isPending}
            onClick={() =>
              save.mutate(
                { lines },
                { onSuccess: () => toast.success("Parcel contents confirmed.") }
              )
            }
          >
            Confirm contents
          </Button>
        </>
      )}
    </section>
  )
}

function ReturnForm({ detail }: { detail: ShipmentStockDetail }) {
  const save = useConfirmReturn(detail.shipment_id)
  const deductions = detail.movements.filter((m) => m.kind === "deduction")
  const [values, setValues] = React.useState<Record<string, { sellable: string; damaged: string }>>(() =>
    Object.fromEntries(deductions.map((m) => [m.movement_id, { sellable: "", damaged: "" }]))
  )
  const [notes, setNotes] = React.useState("")
  const [checked, setChecked] = React.useState(false)
  const [asking, setAsking] = React.useState(false)

  const entries = deductions.map((m) => ({
    movement: m,
    sellable: parseCount(values[m.movement_id].sellable),
    damaged: parseCount(values[m.movement_id].damaged),
  }))
  const problem = entries.some((e) => e.sellable === null || e.damaged === null)
    ? "Enter both numbers for every product. Enter 0 where nothing was received."
    : entries.some((e) => (e.sellable as number) + (e.damaged as number) > e.movement.quantity)
      ? "Sellable plus damaged cannot be more than what was deducted."
      : null
  const restoring = entries.reduce((sum, e) => sum + (e.sellable ?? 0), 0)

  const set = (id: string, key: "sellable" | "damaged", value: string) => {
    setValues({ ...values, [id]: { ...values[id], [key]: value } })
    setChecked(false)
  }

  return (
    <section className="border-primary/40 space-y-2 rounded-md border p-3">
      <h3 className="text-sm font-semibold">Verify the returned parcel (IMS units)</h3>
      <p className="text-muted-foreground text-xs">
        Count what physically arrived. Only sellable units go back, into warehouse 402. This can be
        confirmed once; anything that arrives later must be entered by hand.
      </p>
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>Product</TableHead>
            <TableHead className="text-right">Deducted</TableHead>
            <TableHead className="w-28">Sellable</TableHead>
            <TableHead className="w-28">Damaged</TableHead>
            <TableHead className="text-right">Received</TableHead>
            <TableHead className="text-right">Missing</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {entries.map(({ movement: m, sellable, damaged }) => (
            <TableRow key={m.movement_id}>
              <TableCell>{m.product}</TableCell>
              <TableCell className="text-right tabular-nums">
                {fmt(m.quantity)} {m.count_unit}
              </TableCell>
              <TableCell>
                <Input
                  inputMode="numeric"
                  aria-label={`Sellable units of ${m.product}`}
                  value={values[m.movement_id].sellable}
                  onChange={(e) => set(m.movement_id, "sellable", e.target.value)}
                />
              </TableCell>
              <TableCell>
                <Input
                  inputMode="numeric"
                  aria-label={`Damaged units of ${m.product}`}
                  value={values[m.movement_id].damaged}
                  onChange={(e) => set(m.movement_id, "damaged", e.target.value)}
                />
              </TableCell>
              <TableCell className="text-right tabular-nums">
                {sellable === null || damaged === null || sellable + damaged > m.quantity
                  ? "—"
                  : fmt(sellable + damaged)}
              </TableCell>
              <TableCell className="text-right tabular-nums">
                {sellable === null || damaged === null || sellable + damaged > m.quantity
                  ? "—"
                  : fmt(m.quantity - sellable - damaged)}
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      <Label htmlFor="return-notes">Notes (condition, damage, missing items)</Label>
      <Textarea id="return-notes" value={notes} maxLength={2000} onChange={(e) => setNotes(e.target.value)} />
      <Label className="flex items-center gap-2 text-sm font-normal">
        <Checkbox checked={checked} onCheckedChange={(v) => setChecked(v === true)} />I counted what physically
        arrived and checked its condition.
      </Label>
      {problem && <p className="text-muted-foreground text-xs">{problem}</p>}
      <ErrorNote error={save.error} />
      <Button disabled={Boolean(problem) || !checked || save.isPending} onClick={() => setAsking(true)}>
        Review return receipt
      </Button>
      <ConfirmDialog
        open={asking}
        onOpenChange={setAsking}
        title="Confirm return receipt"
        confirmLabel="Confirm receipt"
        pending={save.isPending}
        description={
          <p>
            <strong>{fmt(restoring)}</strong> sellable units will be added back to warehouse 402. This
            cannot be changed afterwards.
          </p>
        }
        onConfirm={() =>
          save.mutate(
            {
              lines: entries.map((e) => ({
                movement_id: e.movement.movement_id,
                sellable_quantity: e.sellable as number,
                damaged_quantity: e.damaged as number,
              })),
              notes: notes.trim() || null,
            },
            {
              onSuccess: () => {
                setAsking(false)
                toast.success("Return receipt recorded.")
              },
              onError: () => setAsking(false),
            }
          )
        }
      />
    </section>
  )
}

function ManualHandling({ detail }: { detail: ShipmentStockDetail }) {
  const save = useHandleManually(detail.shipment_id)
  const [note, setNote] = React.useState("")
  const [asking, setAsking] = React.useState(false)
  return (
    <section className="space-y-2 rounded-md border border-dashed p-3">
      <h3 className="text-sm font-semibold">Handle this parcel by hand</h3>
      <p className="text-muted-foreground text-xs">
        Use this before correcting its stock yourself. It permanently stops automatic updates for this AWB, so a
        late scan cannot deduct it a second time. It does not change any stock.
      </p>
      <Label htmlFor="manual-note">What will be, or was, done by hand</Label>
      <Textarea id="manual-note" value={note} maxLength={2000} onChange={(e) => setNote(e.target.value)} />
      <ErrorNote error={save.error} />
      <Button variant="outline" disabled={note.trim().length < 3 || save.isPending} onClick={() => setAsking(true)}>
        Mark as handled manually
      </Button>
      <ConfirmDialog
        open={asking}
        onOpenChange={setAsking}
        title="Stop automation for this parcel"
        confirmLabel="Mark as manual"
        pending={save.isPending}
        description={<p>This cannot be undone. No stock changes now; make any correction as an IMS stock adjustment.</p>}
        onConfirm={() => save.mutate(note.trim(), { onSettled: () => setAsking(false) })}
      />
    </section>
  )
}

function ShipmentDialog({ shipmentId, onClose }: { shipmentId: string; onClose: () => void }) {
  const { hasPermission } = useAuth()
  const canWrite = hasPermission("ims.stock.write")
  const query = useShipmentStockDetail(shipmentId)
  const retry = useRetryShipment(shipmentId)
  return (
    <Dialog open onOpenChange={(o) => !o && onClose()}>
      <DialogContent className="max-h-[90vh] overflow-y-auto sm:max-w-3xl">
        <DialogHeader>
          <DialogTitle>
            {query.data ? `${query.data.order_number ?? "Order"} · AWB ${query.data.awb ?? "not assigned"}` : "Shipment"}
          </DialogTitle>
          <DialogDescription>Warehouse 402 stock for this courier shipment.</DialogDescription>
        </DialogHeader>
        <QueryStates isLoading={query.isLoading} isError={query.isError} error={query.error} data={query.data} onRetry={() => query.refetch()}>
          {(d) => (
            <div className="space-y-4">
              <div className="space-y-1">
                <div className="flex flex-wrap items-center gap-2">
                  <StatusBadge status={d.status} />
                  <span className="text-muted-foreground text-xs">Courier status: {d.courier_status.replaceAll("_", " ")}</span>
                  {canWrite && (
                    <Button size="sm" variant="outline" disabled={retry.isPending} onClick={() => retry.mutate(undefined)}>
                      Check again
                    </Button>
                  )}
                </div>
                {d.reason_code && (
                  <p className="text-sm">
                    {REASON_TEXT[d.reason_code] ?? d.reason_code}
                    {reasonDetail(d) ? ` (${reasonDetail(d)})` : ""}
                  </p>
                )}
                <ErrorNote error={retry.error} />
              </div>

              {canWrite ? (
                <ContentsForm key={`${d.contents_confirmed_at}-${d.contents_locked}`} detail={d} />
              ) : (
                <p className="text-muted-foreground text-sm">You can view this shipment but not change it.</p>
              )}
              {canWrite && d.can_confirm_return && <ReturnForm detail={d} />}
              <RtoSection shipmentId={d.shipment_id} block={d.rto} canWrite={canWrite} />
              {d.manual_note && <p className="text-sm">Manual handling note: {d.manual_note}</p>}
              {canWrite && d.can_mark_manual && <ManualHandling detail={d} />}

              {d.movements.length > 0 && (
                <section className="space-y-1">
                  <h3 className="text-sm font-semibold">Stock movements</h3>
                  {d.movements.map((m) => (
                    <p key={m.movement_id} className="text-sm">
                      {m.kind === "deduction" ? "Deducted" : "Restored"} {fmt(m.quantity)} {m.count_unit} ·{" "}
                      {m.product} · {m.created_at ? formatDateTime(m.created_at) : ""}
                      {m.return &&
                        ` · returned: ${m.return.sellable_quantity} sellable, ${m.return.damaged_quantity} damaged, ${m.return.not_received_quantity} not received`}
                    </p>
                  ))}
                  {d.return_notes && <p className="text-muted-foreground text-xs">Notes: {d.return_notes}</p>}
                </section>
              )}

              <section className="space-y-1">
                <h3 className="text-sm font-semibold">Tracking events</h3>
                {d.events.length === 0 && <p className="text-muted-foreground text-sm">No tracking events stored.</p>}
                {d.events.map((e, i) => (
                  <p key={i} className="text-xs">
                    {e.event_timestamp ? formatDateTime(e.event_timestamp) : "—"} · {e.status} · {e.source}
                    {!e.counts_for_stock && " (not used for stock)"}
                  </p>
                ))}
              </section>
            </div>
          )}
        </QueryStates>
      </DialogContent>
    </Dialog>
  )
}

function CheckRow({ check }: { check: SetupCheck }) {
  const state = check.ok === null ? "Info" : check.ok ? "OK" : "Action needed"
  const tone = check.ok === null ? "" : check.ok ? "border-emerald-500 text-emerald-700" : "border-amber-500 text-amber-700"
  return (
    <li className="flex flex-wrap items-start justify-between gap-2 border-b py-2 last:border-0" aria-label={check.label}>
      <div className="min-w-0">
        <p className="text-sm font-medium">{check.label}</p>
        <p className="text-muted-foreground text-xs break-words">{check.detail}</p>
      </div>
      <Badge variant="outline" className={tone}>{state}</Badge>
    </li>
  )
}

function AlertTable({ rows, empty }: { rows: CourierAlert[]; empty: string }) {
  if (rows.length === 0) return <p className="text-muted-foreground py-4 text-sm">{empty}</p>
  return (
    <div className="bg-card overflow-x-auto rounded-md border">
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>Alert</TableHead>
            <TableHead>Order / AWB</TableHead>
            <TableHead>Courier status</TableHead>
            <TableHead>When</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {rows.map((a, i) => (
            <TableRow key={`${a.shipment_id}-${a.kind}-${i}`}>
              <TableCell className="text-sm">
                <Badge variant="outline" className="border-amber-500 text-amber-700">{a.kind}</Badge>
                <div className="text-muted-foreground mt-1 text-xs">{a.courier}{a.message ? ` · ${a.message}` : ""}</div>
              </TableCell>
              <TableCell className="text-sm">
                {a.order_number ?? "—"}
                <div className="text-muted-foreground font-mono text-xs">{a.awb ?? "—"}</div>
              </TableCell>
              <TableCell className="text-xs">{a.courier_status.replaceAll("_", " ")}</TableCell>
              <TableCell className="text-xs whitespace-nowrap">{a.reported_at ? formatDateTime(a.reported_at) : "—"}</TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </div>
  )
}

function CourierHealthTab() {
  const setup = useCourierSetup()
  const alerts = useCourierAlerts()
  return (
    <div className="space-y-6">
      <section className="space-y-2">
        <h2 className="text-sm font-semibold">Setup checks</h2>
        <QueryStates isLoading={setup.isLoading} isError={setup.isError} error={setup.error} data={setup.data} onRetry={() => setup.refetch()}>
          {(s) => (
            <div className="space-y-3">
              <p className="text-muted-foreground text-xs">{s.scope} Secrets are reported as set or not set, never shown.</p>
              <div className="grid gap-4 lg:grid-cols-2">
                {[
                  { title: "Shiprocket", checks: [...s.common, ...s.shiprocket.checks] },
                  { title: "NimbusPost", checks: s.nimbuspost.checks },
                ].map((group) => (
                  <div key={group.title} className="rounded-md border p-3">
                    <h3 className="text-sm font-semibold">{group.title}</h3>
                    <ul>{group.checks.map((c) => <CheckRow key={`${group.title}-${c.key}`} check={c} />)}</ul>
                  </div>
                ))}
              </div>
            </div>
          )}
        </QueryStates>
      </section>
      <QueryStates isLoading={alerts.isLoading} isError={alerts.isError} error={alerts.error} data={alerts.data} onRetry={() => alerts.refetch()}>
        {(a) => (
          <>
            <section className="space-y-2">
              <h2 className="text-sm font-semibold">Damaged or lost parcels</h2>
              <p className="text-muted-foreground text-xs">
                Reported by NimbusPost. Stock is never changed automatically: check the parcel, then use the shipment&apos;s manual handling or an IMS adjustment.
              </p>
              <AlertTable rows={a.damaged_or_lost} empty="No damaged or lost parcels reported." />
            </section>
            <section className="space-y-2">
              <h2 className="text-sm font-semibold">No recent update</h2>
              <p className="text-muted-foreground text-xs">
                Unfinished NimbusPost shipments with no update for more than {a.stale_days} days. NimbusPost only sends webhooks, so a missed update is not fetched again; check the shipment with the courier.
              </p>
              <AlertTable rows={a.stale} empty="Every unfinished NimbusPost shipment has a recent update." />
            </section>
          </>
        )}
      </QueryStates>
    </div>
  )
}

function ShipmentsTab({ onOpen }: { onOpen: (id: string) => void }) {
  const [view, setView] = React.useState("action")
  const [q, setQ] = React.useState("")
  const [page, setPage] = React.useState(1)
  const [find, setFind] = React.useState("")
  const dq = useDebounced(q)
  const dfind = useDebounced(find.trim())
  const query = useShipmentStockList({ view, q: dq.trim(), page })
  const lookup = useShipmentLookup(dfind)

  return (
    <div className="space-y-4">
      <div className="space-y-1">
        <Label htmlFor="find-shipment">Find any courier shipment (to confirm contents before delivery)</Label>
        <Input id="find-shipment" className="max-w-sm" placeholder="AWB or order number, 3+ characters" value={find} onChange={(e) => setFind(e.target.value)} />
        <ErrorNote error={lookup.error} />
        {dfind.length >= 3 && lookup.data?.length === 0 && <p className="text-muted-foreground text-sm">No shipment found.</p>}
        {dfind.length >= 3 &&
          lookup.data?.map((hit) => (
            <button key={hit.shipment_id} type="button" onClick={() => onOpen(hit.shipment_id)} className="hover:bg-muted block rounded-md px-2 py-1 text-left text-sm">
              {hit.order_number} · {hit.awb ?? "no AWB"} · {hit.courier_status.replaceAll("_", " ")}
            </button>
          ))}
      </div>

      <div className="flex flex-wrap gap-3">
        <div className="w-60">
          <SimpleSelect
            value={view}
            onChange={(v) => { setView(v ?? "action"); setPage(1) }}
            options={[
              { value: "action", label: "Needs action" },
              { value: "all", label: "All tracked" },
              ...Object.entries(STATUS_LABEL).map(([value, label]) => ({ value, label })),
            ]}
          />
        </div>
        <Input className="w-56" placeholder="Filter by AWB or order" value={q} onChange={(e) => { setQ(e.target.value); setPage(1) }} />
      </div>

      <QueryStates
        isLoading={query.isLoading} isError={query.isError} error={query.error} data={query.data}
        onRetry={() => query.refetch()} isEmpty={(d) => d.items.length === 0}
        emptyTitle={view === "action" ? "Nothing needs action" : "No shipments here"}
      >
        {(d) => (
          <div className="space-y-3">
            <div className="bg-card overflow-x-auto rounded-md border">
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Order</TableHead>
                    <TableHead>AWB</TableHead>
                    <TableHead>Stock state</TableHead>
                    <TableHead>What is needed</TableHead>
                    <TableHead />
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {d.items.map((row) => (
                    <TableRow key={row.shipment_id}>
                      <TableCell>{row.order_number ?? "—"}</TableCell>
                      <TableCell className="font-mono text-xs">{row.awb ?? "—"}</TableCell>
                      <TableCell><StatusBadge status={row.status} /></TableCell>
                      <TableCell className="max-w-96 text-xs">
                        {row.reason_code
                          ? `${REASON_TEXT[row.reason_code] ?? row.reason_code}${reasonDetail(row) ? ` (${reasonDetail(row)})` : ""}`
                          : row.status === "awaiting_return_verification"
                            ? "Count the returned parcel and confirm the receipt."
                            : row.status === "awaiting_trigger" && !row.contents_confirmed_at
                              ? "Confirm what is in this parcel."
                              : "—"}
                      </TableCell>
                      <TableCell className="text-right">
                        <Button size="sm" variant="outline" onClick={() => onOpen(row.shipment_id)} aria-label={`Open shipment ${row.awb ?? row.order_number}`}>
                          Open
                        </Button>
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
    </div>
  )
}

type Draft = { item: ImsItem | { id: string; name: string }; units: string; unit: string }

function ApproveDialog({ rule, onClose }: { rule: SkuRule | { sku: ""; components: [] }; onClose: () => void }) {
  const approve = useApproveSkuRule()
  const [sku, setSku] = React.useState(rule.sku as string)
  const [drafts, setDrafts] = React.useState<Draft[]>(() =>
    rule.components.map((c) => ({
      item: { id: c.ims_item_id, name: c.product },
      units: String(c.units_per_sale),
      unit: c.count_unit,
    }))
  )
  const [picking, setPicking] = React.useState(false)
  const [checked, setChecked] = React.useState(false)
  const problem = !sku.trim()
    ? "Enter the SKU."
    : drafts.length === 0
      ? "Choose the inventory product this SKU takes stock from."
      : drafts.some((d) => parseQty(d.units) === null || !d.unit.trim())
        ? "Enter the units per sale and the counting unit. There is no default."
        : null
  const change = (index: number, patch: Partial<Draft>) => {
    setDrafts(drafts.map((d, i) => (i === index ? { ...d, ...patch } : d)))
    setChecked(false)
  }
  return (
    <Dialog open onOpenChange={(o) => !o && onClose()}>
      <DialogContent className="sm:max-w-xl">
        <DialogHeader>
          <DialogTitle>Approve SKU conversion</DialogTitle>
          <DialogDescription>
            How many IMS units leave warehouse 402 when one unit of this SKU is sold. Add several products only for a kit.
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-3">
          <div className="space-y-1">
            <Label htmlFor="rule-sku">SKU</Label>
            <Input id="rule-sku" value={sku} disabled={Boolean(rule.sku)} onChange={(e) => setSku(e.target.value)} />
          </div>
          {drafts.map((d, i) => (
            <div key={d.item.id} className="space-y-2 rounded-md border p-2">
              <div className="flex items-center justify-between gap-2">
                <span className="text-sm font-medium">{d.item.name}</span>
                <Button size="sm" variant="ghost" onClick={() => setDrafts(drafts.filter((_, x) => x !== i))}>Remove</Button>
              </div>
              <div className="grid grid-cols-2 gap-2">
                <Input inputMode="numeric" aria-label={`Units per sale of ${d.item.name}`} placeholder="Units per sale" value={d.units} onChange={(e) => change(i, { units: e.target.value })} />
                <Input aria-label={`Counting unit of ${d.item.name}`} placeholder="Counting unit, e.g. Bottle" maxLength={40} value={d.unit} onChange={(e) => change(i, { unit: e.target.value })} />
              </div>
            </div>
          ))}
          <Button variant="outline" onClick={() => setPicking(true)}>Add inventory product</Button>
          <Label className="flex items-center gap-2 text-sm font-normal">
            <Checkbox checked={checked} onCheckedChange={(v) => setChecked(v === true)} />I have verified this
            conversion against the physical packaging.
          </Label>
          {problem && <p className="text-muted-foreground text-xs">{problem}</p>}
          <ErrorNote error={approve.error} />
          <Button
            disabled={Boolean(problem) || !checked || approve.isPending}
            onClick={() =>
              approve.mutate(
                {
                  sku: sku.trim(),
                  components: drafts.map((d) => ({
                    ims_item_id: d.item.id,
                    units_per_sale: parseQty(d.units) as number,
                    count_unit: d.unit.trim(),
                  })),
                },
                { onSuccess: () => { toast.success("Conversion approved."); onClose() } }
              )
            }
          >
            Approve conversion
          </Button>
        </div>
        <ItemPickerDialog
          open={picking}
          onOpenChange={setPicking}
          kinds={["finished"]}
          onPick={(item) => {
            if (!drafts.some((d) => d.item.id === item.id)) setDrafts([...drafts, { item, units: "", unit: "" }])
            setChecked(false)
          }}
        />
      </DialogContent>
    </Dialog>
  )
}

function SkuRulesTab() {
  const { hasPermission } = useAuth()
  const canManage = hasPermission("ims.manage")
  const query = useSkuRules()
  const revoke = useRevokeSkuRule()
  const [editing, setEditing] = React.useState<SkuRule | { sku: ""; components: [] } | null>(null)
  const [revoking, setRevoking] = React.useState<string | null>(null)
  const [q, setQ] = React.useState("")
  const [onlyPending, setOnlyPending] = React.useState(false)

  return (
    <div className="space-y-3">
      <VerifiedTableBox />
      <div className="flex flex-wrap items-center gap-3">
        <Input className="w-56" placeholder="Search SKU" value={q} onChange={(e) => setQ(e.target.value)} />
        <Label className="flex items-center gap-2 text-sm font-normal">
          <Checkbox checked={onlyPending} onCheckedChange={(v) => setOnlyPending(v === true)} />Only SKUs awaiting approval
        </Label>
        {canManage && <Button variant="outline" onClick={() => setEditing({ sku: "", components: [] })}>Add another SKU</Button>}
      </div>
      <ErrorNote error={revoke.error} />
      <QueryStates isLoading={query.isLoading} isError={query.isError} error={query.error} data={query.data} onRetry={() => query.refetch()} isEmpty={(d) => d.length === 0} emptyTitle="No SKUs found">
        {(rules) => {
          const shown = rules.filter(
            (r) => r.sku.toLowerCase().includes(q.trim().toLowerCase()) && (!onlyPending || !r.approved)
          )
          return (
            <div className="space-y-2">
              <p className="text-muted-foreground text-sm">
                {rules.filter((r) => !r.approved).length} of {rules.length} SKUs await approval. Their shipments stay blocked.
              </p>
              <div className="bg-card overflow-x-auto rounded-md border">
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>SKU</TableHead>
                      <TableHead>Conversion</TableHead>
                      <TableHead />
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {shown.map((r) => (
                      <TableRow key={r.sku}>
                        <TableCell>
                          <div className="font-mono text-xs">{r.sku}</div>
                          {r.variant_title && <div className="text-muted-foreground text-xs">{r.variant_title}</div>}
                        </TableCell>
                        <TableCell className="text-sm">
                          {r.approved ? (
                            r.components.map((c) => (
                              <div key={c.ims_item_id}>1 sold = {c.units_per_sale} {c.count_unit} · {c.product}</div>
                            ))
                          ) : (
                            <Badge variant="outline" className="border-amber-500 text-amber-700">Awaiting approval</Badge>
                          )}
                        </TableCell>
                        <TableCell className="space-x-2 text-right">
                          {canManage && (
                            <Button size="sm" variant="outline" onClick={() => setEditing(r)} aria-label={`${r.approved ? "Change" : "Approve"} ${r.sku}`}>
                              {r.approved ? "Change" : "Approve"}
                            </Button>
                          )}
                          {canManage && r.approved && (
                            <Button size="sm" variant="ghost" onClick={() => setRevoking(r.sku)} aria-label={`Revoke ${r.sku}`}>Revoke</Button>
                          )}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            </div>
          )
        }}
      </QueryStates>
      {editing && <ApproveDialog rule={editing} onClose={() => setEditing(null)} />}
      <ConfirmDialog
        open={revoking !== null}
        onOpenChange={(o) => !o && setRevoking(null)}
        title="Revoke conversion"
        confirmLabel="Revoke"
        pending={revoke.isPending}
        description={<p>New shipments containing {revoking} will be blocked. Past stock movements do not change.</p>}
        onConfirm={() => revoking && revoke.mutate(revoking, { onSettled: () => setRevoking(null) })}
      />
    </div>
  )
}

const HISTORY_VIEWS = [
  { label: "Shipments by day", value: "today" },
  { label: "Picked Up", value: "picked_up" },
  { label: "RTO Delivered", value: "rto_delivered" },
  { label: "Warehouse 402 stock", value: "stock" },
  { label: "All inventory movements", value: "movements" },
]

/** Inventory History: courier shipments of any day (with expected and actual
 * stock), Warehouse 402 balances, or every stock movement actually recorded. */
function HistoryViews() {
  const [view, setView] = React.useState("today")
  // One selected day for all three courier views, so switching view keeps it.
  const [day, setDay] = React.useState(() => istDateKey(new Date()))
  return (
    <div className="space-y-4">
      <div role="radiogroup" aria-label="History view" className="flex flex-wrap gap-2">
        {HISTORY_VIEWS.map((v) => (
          <Button
            key={v.value}
            role="radio"
            aria-checked={view === v.value}
            size="sm"
            variant={view === v.value ? "default" : "outline"}
            onClick={() => setView(v.value)}
          >
            {v.label}
          </Button>
        ))}
      </div>
      {view === "movements" ? (
        <InventoryHistory />
      ) : view === "stock" ? (
        <WarehouseStockView />
      ) : (
        <CourierDayShipments
          key={view}
          day={day}
          onDayChange={setDay}
          status={view === "today" ? undefined : (view as "picked_up" | "rto_delivered")}
        />
      )}
    </div>
  )
}

const STATE_LABEL: Record<string, string> = {
  ready: "Ready",
  replace: "Replaces a different rule",
  approved: "In use",
  held: "Held",
}

/** The business-verified SKU table, applied to the stock rules in one step. */
function VerifiedTableBox() {
  const { hasPermission } = useAuth()
  const plan = useVerifiedTable()
  const apply = useApplyVerifiedTable()
  const [asking, setAsking] = React.useState(false)
  const p = plan.data
  if (!p) return null
  const replace = p.counts.replace ?? 0
  const ready = (p.counts.ready ?? 0) + replace
  const held = p.items.filter((e) => e.state === "held")
  const reasons = Array.from(new Set(held.map((e) => e.reason ?? "")))
  return (
    <section aria-label="Verified SKU table" className="bg-card space-y-2 rounded-lg border p-3 text-sm">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h3 className="font-semibold">Verified SKU table</h3>
          <p className="text-muted-foreground text-xs">
            Every product is counted in Outers: the smallest pack is 1 Outer, the next 2, the next 3 (Herbal Masala
            bulk = 21). {fmt(p.counts.approved ?? 0)} in use, {fmt(ready)} to approve
            {replace ? ` (${fmt(replace)} replacing a different rule)` : ""}, {fmt(held.length)} held.
          </p>
        </div>
        {hasPermission("ims.manage") && ready > 0 && (
          <Button size="sm" onClick={() => setAsking(true)} disabled={apply.isPending}>
            Approve {fmt(ready)} conversions
          </Button>
        )}
      </div>
      {held.length > 0 && (
        <ul className="text-muted-foreground list-disc pl-5 text-xs">
          {reasons.map((r) => (
            <li key={r}>
              {held.filter((e) => (e.reason ?? "") === r).map((e) => e.sku).join(", ")}: {r}
            </li>
          ))}
        </ul>
      )}
      <details>
        <summary className="cursor-pointer text-xs font-medium">Show every conversion</summary>
        <table className="mt-2 w-full text-xs">
          <thead className="text-muted-foreground text-left">
            <tr>
              <th className="py-1 pr-2">SKU</th>
              <th className="py-1 pr-2">Product</th>
              <th className="py-1 pr-2">One sale takes</th>
              <th className="py-1 pr-2">From stock record</th>
              <th className="py-1">State</th>
            </tr>
          </thead>
          <tbody>
            {p.items.map((e) => (
              <tr key={e.sku} className="border-t">
                <td className="py-1 pr-2 font-mono">{e.sku}</td>
                <td className="py-1 pr-2">{e.product}</td>
                <td className="py-1 pr-2">
                  {e.units_per_sale} {e.unit}
                  {e.units_per_sale === 1 ? "" : "s"}
                </td>
                <td className="py-1 pr-2 font-mono">{e.state === "held" ? "—" : e.stock_sku}</td>
                <td className="py-1">{STATE_LABEL[e.state]}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </details>
      <ConfirmDialog
        open={asking}
        onOpenChange={setAsking}
        title="Approve the verified SKU table"
        confirmLabel="Approve"
        pending={apply.isPending}
        description={
          <p>
            {fmt(ready)} SKUs will get the conversion from the verified table, in Outers (for example AW-HM-PN-180 = 3
            Outers). {replace ? "A different existing rule is replaced and kept in the audit. " : ""}Held SKUs do not
            change. No stock moves now.
          </p>
        }
        onConfirm={() =>
          apply.mutate(undefined, {
            onSuccess: (r) => {
              setAsking(false)
              toast.success(`${r.approved.length} conversions approved${r.failed.length ? `, ${r.failed.length} refused` : ""}.`)
            },
            onError: () => setAsking(false),
          })
        }
      />
    </section>
  )
}

export default function ShipmentStockPage() {
  const [open, setOpen] = React.useState<string | null>(null)
  return (
    <div className="space-y-4">
      <PageHeader
        title="Courier Stock Automation"
        description="Warehouse 402 stock for Shiprocket and NimbusPost shipments: what was deducted and what came back."
      />
      <Tabs defaultValue="overview">
        <TabsList>
          <TabsTrigger value="overview">Overview</TabsTrigger>
          <TabsTrigger value="history">Inventory History</TabsTrigger>
          <TabsTrigger value="more">More</TabsTrigger>
        </TabsList>
        <TabsContent value="overview" className="space-y-4">
          <SummaryBox />
          <p className="text-muted-foreground text-xs">
            Open <strong>Inventory History</strong> to see which products were deducted and which were added back
            through RTO returns.
          </p>
        </TabsContent>
        <TabsContent value="history">
          <HistoryViews />
        </TabsContent>
        <TabsContent value="more">
          <p className="text-muted-foreground mb-3 text-sm">
            SKU conversions, parcels and returns, and courier health.
          </p>
          <Tabs defaultValue="skus">
            <TabsList>
              <TabsTrigger value="skus">SKU conversions</TabsTrigger>
              <TabsTrigger value="shipments">Parcels</TabsTrigger>
              <TabsTrigger value="returns">NimbusPost returns</TabsTrigger>
              <TabsTrigger value="activity">Needs attention</TabsTrigger>
              <TabsTrigger value="health">Courier health</TabsTrigger>
            </TabsList>
            <TabsContent value="skus"><SkuRulesTab /></TabsContent>
            <TabsContent value="shipments"><ShipmentsTab onOpen={setOpen} /></TabsContent>
            <TabsContent value="returns"><RtoReturnsTab onOpen={setOpen} /></TabsContent>
            <TabsContent value="activity"><ActivityTab onOpen={setOpen} reasonText={REASON_TEXT} statusLabel={STATUS_LABEL} /></TabsContent>
            <TabsContent value="health"><CourierHealthTab /></TabsContent>
          </Tabs>
        </TabsContent>
      </Tabs>
      {open && <ShipmentDialog key={open} shipmentId={open} onClose={() => setOpen(null)} />}
    </div>
  )
}
