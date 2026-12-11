"use client"

import { fmt } from "@/components/ims/common"
import { useActivation, useStockSummary } from "@/services/ims-shipment-stock"

function Switch({ label, on }: { label: string; on: boolean | undefined }) {
  return (
    <li className="flex items-center gap-1.5 text-sm">
      <span
        aria-hidden
        className={`size-2 rounded-full ${on ? "bg-emerald-500" : "bg-muted-foreground/40"}`}
      />
      <span className="text-muted-foreground">{label}:</span>
      <strong>{on === undefined ? "—" : on ? "ON" : "OFF"}</strong>
    </li>
  )
}

function Metric({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div>
      <p className="text-muted-foreground text-xs">{label}</p>
      <p className="text-2xl font-semibold tabular-nums">{value}</p>
      {hint && <p className="text-muted-foreground text-xs">{hint}</p>}
    </div>
  )
}

/** The one summary box: three ON/OFF switches and the few numbers that matter.
 * Deliberately no configuration messages and no review queues (those stay in the
 * backend and under "More"). The switches report what the server really says. */
export function SummaryBox() {
  const activation = useActivation()
  const summary = useStockSummary()
  const controls = activation.data?.controls
  const stockOn = controls?.warehouse_402_stock
  const s = summary.data

  return (
    <section aria-label="Courier Stock Automation summary" className="bg-card border-border space-y-4 rounded-lg border p-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="text-base font-semibold">Courier Stock Automation</h2>
          {stockOn === false && (
            <p className="text-muted-foreground text-xs">Stock is not being updated automatically yet.</p>
          )}
        </div>
        <ul aria-label="Automation switches" className="flex flex-wrap gap-x-5 gap-y-1">
          <Switch label="Courier tracking" on={controls?.courier_tracking_ingestion} />
          <Switch label="Warehouse 402 stock automation" on={stockOn} />
          <Switch label="OMS box inventory automation" on={controls?.oms_box_inventory} />
        </ul>
      </div>
      {activation.isError && (
        <p className="text-muted-foreground text-xs">Automation status is unavailable right now.</p>
      )}

      <div className="grid grid-cols-2 gap-4 border-t pt-4 sm:grid-cols-3">
        <Metric
          label="Total deductions"
          value={s ? fmt(s.deductions.units) : "—"}
          hint={s ? `units out of Warehouse ${s.warehouse_code}` : undefined}
        />
        <Metric
          label="Total RTO additions"
          value={s ? fmt(s.additions.units) : "—"}
          hint={s ? `units added back to Warehouse ${s.warehouse_code}` : undefined}
        />
        {s && s.awaiting_receipt > 0 && (
          <Metric
            label="Pending stock movements"
            value={fmt(s.awaiting_receipt)}
            hint="returned parcels waiting to be received"
          />
        )}
      </div>
      {s?.today && (
        <div aria-label="Today" className="border-t pt-4">
          <p className="text-muted-foreground mb-2 text-xs font-medium uppercase">Today (IST)</p>
          <div className="grid grid-cols-2 gap-4 sm:grid-cols-5">
            <Metric label="Today's Picked Up shipments" value={fmt(s.today.picked_up_shipments)} hint="courier status; the only stock trigger" />
            <Metric label="Today's RTO Delivered shipments" value={fmt(s.today.rto_delivered_shipments)} hint="courier status" />
            <Metric label="Today's stock deductions" value={fmt(s.today.deductions.units)} hint="units actually deducted" />
            <Metric label="Today's RTO stock additions" value={fmt(s.today.additions.units)} hint="units actually added back" />
            <Metric label="Held for review" value={fmt(s.today.held_shipments?.total ?? 0)} hint="not deducted: see Courier shipments for the reason" />
          </div>
        </div>
      )}
      {summary.isError && <p className="text-muted-foreground text-xs">Totals are unavailable right now.</p>}
      {s && s.test_entries > 0 && (
        <p className="text-muted-foreground text-xs">
          Includes {fmt(s.test_entries)} test {s.test_entries === 1 ? "entry" : "entries"} (demo orders).
        </p>
      )}
    </section>
  )
}
