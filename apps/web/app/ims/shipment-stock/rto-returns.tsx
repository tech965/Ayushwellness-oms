"use client"

import * as React from "react"
import { toast } from "sonner"

import { ConfirmDialog, ErrorNote, fmt, Pager, SimpleSelect, useDebounced } from "@/components/ims/common"
import { QueryStates } from "@/components/shared/query-states"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { Textarea } from "@/components/ui/textarea"
import { useAuth } from "@/lib/auth-context"
import { formatDateTime } from "@/lib/format"
import { useReceiveRto, useReconcileRto, useRtoReturns } from "@/services/ims-shipment-stock"
import type { RtoBlock, RtoDecision, RtoReceipt, RtoView } from "@/types/ims-shipment-stock"

const VIEW_LABEL: Record<RtoView, string> = {
  awaiting: "Awaiting receipt",
  unreconciled: "Awaiting stock reconciliation",
  reconciled: "Reconciled",
}

const DECISION_SHORT: Record<RtoDecision, string> = {
  still_in_stock: "Still counted in stock",
  already_removed: "Was already removed",
  handled_elsewhere: "Handled elsewhere",
}

const BLOCKER_TEXT: Record<string, string> = {
  contents_unconfirmed: "Confirm what was in this parcel (above) first.",
  sku_not_approved: "Approve a unit conversion for these SKUs first:",
  order_changed_reconfirm_contents: "The order's items changed. Confirm the contents again:",
  allocation_exceeds_order: "The confirmed quantities exceed what the order still has:",
  mapped_item_inactive: "A mapped inventory item is inactive:",
  conflicting_count_units: "The same product is mapped with two counting units:",
  warehouse_402_unavailable: "Warehouse 402 is missing or inactive.",
  source_warehouse_unavailable: "The warehouse chosen as the supplier is missing or inactive.",
}

/** Nothing was entered for blank or non-whole input; "0" is a real answer. */
const parseCount = (value: string) => (/^\d+$/.test(value.trim()) ? Number(value) : null)

const when = (iso: string | null) => (iso ? formatDateTime(iso) : "—")
const signed = (n: number) => `${n > 0 ? "+" : "−"}${fmt(Math.abs(n))}`

export function RtoReturnsTab({ onOpen }: { onOpen: (shipmentId: string) => void }) {
  const [view, setView] = React.useState<RtoView>("awaiting")
  const [q, setQ] = React.useState("")
  const [page, setPage] = React.useState(1)
  const dq = useDebounced(q)
  const query = useRtoReturns({ view, q: dq.trim(), page })
  const counts = query.data?.counts

  return (
    <div className="space-y-3">
      <p className="text-muted-foreground text-sm">
        NimbusPost parcels the courier reports as returned. Recording what arrived changes no stock; a parcel with no
        earlier deduction is then reconciled separately.
      </p>
      <div className="flex flex-wrap gap-3">
        <div className="w-72">
          <SimpleSelect
            value={view}
            onChange={(v) => { setView((v as RtoView) ?? "awaiting"); setPage(1) }}
            options={(Object.keys(VIEW_LABEL) as RtoView[]).map((value) => ({
              value,
              label: counts ? `${VIEW_LABEL[value]} (${counts[value]})` : VIEW_LABEL[value],
            }))}
          />
        </div>
        <Input className="w-56" aria-label="Filter returns" placeholder="Filter by AWB or order" value={q}
          onChange={(e) => { setQ(e.target.value); setPage(1) }} />
      </div>
      <QueryStates
        isLoading={query.isLoading} isError={query.isError} error={query.error} data={query.data}
        onRetry={() => query.refetch()} isEmpty={(d) => d.items.length === 0} emptyTitle="No returns here"
      >
        {(d) => (
          <div className="space-y-3">
            <div className="bg-card overflow-x-auto rounded-md border">
              <Table aria-label="NimbusPost returns">
                <TableHeader>
                  <TableRow>
                    <TableHead>Order</TableHead>
                    <TableHead>AWB</TableHead>
                    <TableHead>Courier RTO Delivered</TableHead>
                    <TableHead>Next step</TableHead>
                    <TableHead />
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {d.items.map((row) => (
                    <TableRow key={row.shipment_id}>
                      <TableCell>{row.order_number ?? "—"}</TableCell>
                      <TableCell className="font-mono text-xs">{row.awb ?? "—"}</TableCell>
                      <TableCell className="text-xs">{when(row.rto_delivered_at)}</TableCell>
                      <TableCell className="text-xs">
                        {row.decision
                          ? DECISION_SHORT[row.decision]
                          : row.receipt_id
                            ? "A manager reconciles the stock."
                            : row.has_deduction
                              ? "Confirm the return against its deduction."
                              : "Count the parcel and record the receipt."}
                      </TableCell>
                      <TableCell className="text-right">
                        <Button size="sm" variant="outline" onClick={() => onOpen(row.shipment_id)}
                          aria-label={`Open return ${row.awb ?? row.order_number}`}>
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

function ReceiptForm({ shipmentId, block }: { shipmentId: string; block: RtoBlock }) {
  const save = useReceiveRto(shipmentId)
  const expected = block.expected ?? []
  const [values, setValues] = React.useState<Record<string, { sellable: string; damaged: string }>>({})
  const [notes, setNotes] = React.useState("")
  const [checked, setChecked] = React.useState(false)
  const [asking, setAsking] = React.useState(false)

  const entries = expected.map((line) => ({
    line,
    sellable: parseCount(values[line.product_key]?.sellable ?? ""),
    damaged: parseCount(values[line.product_key]?.damaged ?? ""),
  }))
  const problem = entries.some((e) => e.sellable === null || e.damaged === null)
    ? "Enter both numbers for every product. Enter 0 where nothing was received."
    : entries.some((e) => (e.sellable as number) + (e.damaged as number) > e.line.expected_quantity)
      ? "Sellable plus damaged cannot be more than what was expected."
      : null

  const set = (key: string, field: "sellable" | "damaged", value: string) => {
    setValues({ ...values, [key]: { ...(values[key] ?? { sellable: "", damaged: "" }), [field]: value } })
    setChecked(false)
  }

  return (
    <section className="border-primary/40 space-y-2 rounded-md border p-3">
      <h3 className="text-sm font-semibold">Record the returned parcel (IMS units)</h3>
      <p className="text-muted-foreground text-xs">
        No stock was deducted for this parcel. Saving records what arrived and <strong>changes no stock</strong>. It can
        be recorded once. Do not also enter these goods as an IMS stock return or adjustment.
      </p>
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>Product</TableHead>
            <TableHead className="text-right">Expected</TableHead>
            <TableHead className="w-28">Sellable</TableHead>
            <TableHead className="w-28">Damaged</TableHead>
            <TableHead className="text-right">Missing</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {entries.map(({ line, sellable, damaged }) => (
            <TableRow key={line.product_key}>
              <TableCell>{line.product}</TableCell>
              <TableCell className="text-right tabular-nums">
                {fmt(line.expected_quantity)} {line.count_unit}
              </TableCell>
              {(["sellable", "damaged"] as const).map((field) => (
                <TableCell key={field}>
                  <Input
                    inputMode="numeric"
                    aria-label={`Returned ${field} units of ${line.product}`}
                    value={values[line.product_key]?.[field] ?? ""}
                    onChange={(e) => set(line.product_key, field, e.target.value)}
                  />
                </TableCell>
              ))}
              <TableCell className="text-right tabular-nums">
                {sellable === null || damaged === null || sellable + damaged > line.expected_quantity
                  ? "—"
                  : fmt(line.expected_quantity - sellable - damaged)}
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      <Label htmlFor="rto-notes">Notes (condition, damage, missing items)</Label>
      <Textarea id="rto-notes" value={notes} maxLength={2000} onChange={(e) => setNotes(e.target.value)} />
      <Label className="flex items-center gap-2 text-sm font-normal">
        <Checkbox checked={checked} onCheckedChange={(v) => setChecked(v === true)} />I counted what physically
        arrived and checked its condition.
      </Label>
      {problem && <p className="text-muted-foreground text-xs">{problem}</p>}
      <ErrorNote error={save.error} />
      <Button disabled={Boolean(problem) || !checked || save.isPending} onClick={() => setAsking(true)}>
        Review receipt
      </Button>
      <ConfirmDialog
        open={asking}
        onOpenChange={setAsking}
        title="Record return receipt"
        confirmLabel="Record receipt"
        pending={save.isPending}
        description={<p>No stock will change now. This receipt cannot be edited afterwards.</p>}
        onConfirm={() =>
          save.mutate(
            {
              lines: entries.map((e) => ({
                product_key: e.line.product_key,
                expected_quantity: e.line.expected_quantity,
                sellable_quantity: e.sellable as number,
                damaged_quantity: e.damaged as number,
              })),
              notes: notes.trim() || null,
            },
            {
              onSuccess: () => {
                setAsking(false)
                toast.success("Receipt recorded. No stock changed.")
              },
              onError: () => setAsking(false),
            }
          )
        }
      />
    </section>
  )
}

function ReconcileForm({ receipt }: { receipt: RtoReceipt }) {
  const save = useReconcileRto(receipt.receipt_id)
  // Deliberately nothing selected: the person deciding must choose.
  const [decision, setDecision] = React.useState<RtoDecision | null>(null)
  const [note, setNote] = React.useState("")
  const [checked, setChecked] = React.useState(false)
  const [asking, setAsking] = React.useState(false)
  const chosen = receipt.options?.find((o) => o.decision === decision)
  const problem = !chosen
    ? "Choose how the stock figure treats these goods."
    : note.trim().length < 3
      ? "Write what you checked."
      : null
  const effect = (option: NonNullable<RtoReceipt["options"]>[number]) =>
    option.changes.length
      ? option.changes.map((c) => `${c.product}: ${signed(c.quantity_change)} ${c.count_unit} (${c.type})`).join("; ")
      : "No stock change."

  return (
    <div className="space-y-2">
      <h4 className="text-sm font-semibold">Reconcile the stock</h4>
      <p className="text-muted-foreground text-xs">
        Parcel left the warehouse: {when(receipt.left_warehouse_at)} · Warehouse 402 stock count:{" "}
        {receipt.stock_count_at ? formatDateTime(receipt.stock_count_at) : "not recorded"}
      </p>
      {receipt.related_entries.length > 0 && (
        <div className="rounded-md border border-amber-500/50 p-2 text-xs">
          <p className="font-medium">Other stock entries for these products since it left. Check they do not already cover it:</p>
          <ul className="list-disc pl-5">
            {receipt.related_entries.map((e, i) => (
              <li key={i}>
                {when(e.occurred_at)} · {e.movement_type.replaceAll("_", " ")} · {e.product} ·{" "}
                {signed(e.quantity_change)} · {e.reference_no}
              </li>
            ))}
          </ul>
        </div>
      )}
      <fieldset className="space-y-2">
        <legend className="sr-only">Stock decision</legend>
        {receipt.options?.map((o) => (
          <label key={o.decision} className="flex cursor-pointer items-start gap-2 rounded-md border p-2 text-sm">
            <input type="radio" name={`decision-${receipt.receipt_id}`} className="mt-1" checked={decision === o.decision}
              onChange={() => { setDecision(o.decision); setChecked(false) }} />
            <span>
              {o.label}
              <span className="text-muted-foreground block text-xs">{effect(o)}</span>
            </span>
          </label>
        ))}
      </fieldset>
      <Label htmlFor="reconcile-note">What you checked</Label>
      <Textarea id="reconcile-note" value={note} maxLength={2000} onChange={(e) => setNote(e.target.value)} />
      <Label className="flex items-center gap-2 text-sm font-normal">
        <Checkbox checked={checked} onCheckedChange={(v) => setChecked(v === true)} />I have checked the stock records
        and this choice is correct.
      </Label>
      {problem && <p className="text-muted-foreground text-xs">{problem}</p>}
      <ErrorNote error={save.error} />
      <Button disabled={Boolean(problem) || !checked || save.isPending} onClick={() => setAsking(true)}>
        Review reconciliation
      </Button>
      <ConfirmDialog
        open={asking}
        onOpenChange={setAsking}
        title="Apply stock decision"
        confirmLabel="Apply"
        pending={save.isPending}
        description={
          chosen && (
            <div className="space-y-1">
              <p>{chosen.label}</p>
              <p className="font-medium">{effect(chosen)}</p>
              <p>This can be done once and cannot be changed.</p>
            </div>
          )
        }
        onConfirm={() =>
          chosen &&
          save.mutate(
            { decision: chosen.decision, note: note.trim() },
            {
              onSuccess: () => {
                setAsking(false)
                toast.success("Return reconciled.")
              },
              onError: () => setAsking(false),
            }
          )
        }
      />
    </div>
  )
}

function ReceiptSummary({ receipt }: { receipt: RtoReceipt }) {
  const { hasPermission } = useAuth()
  const done = receipt.reconciliation
  return (
    <section className="space-y-2 rounded-md border p-3">
      <h3 className="text-sm font-semibold">Return received without a stock deduction</h3>
      <p className="text-muted-foreground text-xs">
        {when(receipt.confirmed_at)} · {receipt.confirmed_by ?? "—"}
        {receipt.notes ? ` · ${receipt.notes}` : ""}
      </p>
      {receipt.lines.map((l) => (
        <p key={l.receipt_line_id} className="text-sm">
          {l.product}: expected {fmt(l.expected_quantity)} {l.count_unit} · {fmt(l.sellable_quantity)} sellable ·{" "}
          {fmt(l.damaged_quantity)} damaged · {fmt(l.missing_quantity)} missing
        </p>
      ))}
      {done ? (
        <div className="text-sm">
          <p className="font-medium">{done.label}</p>
          <p className="text-muted-foreground text-xs">
            {when(done.decided_at)} · {done.decided_by ?? "—"} · {done.note}
          </p>
          {done.adjustments.length === 0 && <p className="text-xs">No stock change.</p>}
          {done.adjustments.map((a) => (
            <p key={a.adjustment_id} className="text-xs">
              {a.product}: {signed(a.direction === "in" ? a.quantity : -a.quantity)} {a.count_unit} ({a.type}) ·{" "}
              {a.reference_no}
            </p>
          ))}
        </div>
      ) : hasPermission("ims.manage") ? (
        <ReconcileForm receipt={receipt} />
      ) : (
        <p className="text-sm">Awaiting stock reconciliation by an inventory manager. No stock has changed.</p>
      )}
    </section>
  )
}

/** The NimbusPost return part of one shipment. Renders nothing for other couriers. */
export function RtoSection({ shipmentId, block, canWrite }: { shipmentId: string; block?: RtoBlock; canWrite: boolean }) {
  if (!block?.applicable) return null
  if (block.receipt) return <ReceiptSummary receipt={block.receipt} />
  if (!block.rto_delivered_at || block.has_deduction) return null
  if (block.blocker)
    return (
      <p role="status" className="rounded-md border border-amber-500/50 p-3 text-sm">
        This parcel was returned and can be received once this is fixed. {BLOCKER_TEXT[block.blocker] ?? block.blocker}{" "}
        {block.blocker_skus?.join(", ")}
      </p>
    )
  if (!block.can_receive) return null
  if (!canWrite) return <p className="text-sm">This returned parcel is awaiting receipt by warehouse staff.</p>
  return <ReceiptForm shipmentId={shipmentId} block={block} />
}
