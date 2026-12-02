"use client"

import * as React from "react"
import { AlertTriangle, ChevronDown, ChevronLeft, ChevronRight, Download, X } from "lucide-react"
import { toast } from "sonner"

import { fmt, useDebounced } from "@/components/ims/common"
import { PageHeader } from "@/components/shared/page-header"
import { QueryStates } from "@/components/shared/query-states"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { getApiErrorMessage } from "@/lib/api-client"
import { istDateKey } from "@/lib/ist-date"
import { downloadOrderCohort, useCohortMonths, useOrderCohort } from "@/services/ims-order-cohort"
import type {
  Bucket,
  CohortCategory,
  CohortDay,
  CohortMonth,
  CohortProduct,
  CohortQuery,
  CohortUnit,
  OrderCohortReport,
  OrderStatus,
} from "@/types/ims-order-cohort"

const PAGE_SIZE = 25
const UNITS: CohortUnit[] = ["Outer", "Bottle", "Jar"]
const MONTH_NAMES = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]

const STATUSES: OrderStatus[] = [
  "delivered",
  "partially_delivered",
  "pending",
  "processing",
  "in_transit",
  "out_for_delivery",
  "rto",
  "cancelled",
  "other",
]
const STATUS_LABEL: Record<OrderStatus, string> = {
  delivered: "Delivered",
  partially_delivered: "Partially delivered",
  pending: "Pending",
  processing: "Processing",
  in_transit: "In transit",
  out_for_delivery: "Out for delivery",
  rto: "RTO",
  cancelled: "Cancelled",
  other: "Other / unclassified",
}
const STATUS_TONE: Record<OrderStatus, string> = {
  delivered: "border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-400",
  partially_delivered: "border-teal-500/40 bg-teal-500/10 text-teal-700 dark:text-teal-400",
  pending: "border-slate-400/50 bg-slate-500/10 text-slate-700 dark:text-slate-300",
  processing: "border-sky-500/40 bg-sky-500/10 text-sky-700 dark:text-sky-400",
  in_transit: "border-blue-500/40 bg-blue-500/10 text-blue-700 dark:text-blue-400",
  out_for_delivery: "border-indigo-500/40 bg-indigo-500/10 text-indigo-700 dark:text-indigo-400",
  rto: "border-orange-500/40 bg-orange-500/10 text-orange-700 dark:text-orange-400",
  cancelled: "border-red-500/40 bg-red-500/10 text-red-700 dark:text-red-400",
  other: "border-amber-500/50 bg-amber-500/10 text-amber-800 dark:text-amber-400",
}
const OTHER_SUB: Record<string, string> = {
  unconfirmed_rto: "Unconfirmed RTO (courier has not confirmed)",
  conflict: "Shopify and Shiprocket conflict",
  no_delivery_status: "Fulfilled, no delivery status",
  lost_or_damaged: "Lost, destroyed or untraceable",
  shiprocket_without_fulfilment: "Shiprocket shipment, no Shopify fulfilment",
  ambiguous_reference: "Shared AWB (ambiguous)",
  unrecognised_status: "Unrecognised Shopify status",
  no_lines: "No line items",
  unclassified: "Unclassified",
}
const RTO_SUB: Record<string, string> = {
  rto_returned: "back at seller",
  rto_in_transit: "in transit",
  rto_initiated: "initiated",
}
const BUCKET_COLUMNS: { key: Bucket; label: string }[] = [
  { key: "delivered", label: "Delivered" },
  { key: "in_transit", label: "In transit" },
  { key: "out_for_delivery", label: "Out for delivery" },
  { key: "processing", label: "Processing" },
  { key: "pending", label: "Pending" },
  { key: "rto", label: "RTO" },
  { key: "cancelled", label: "Cancelled" },
  { key: "other", label: "Other" },
]

const SELECT = "border-input bg-background h-9 rounded-md border px-2 text-sm"

// ------------------------------------------------------------------------------ small helpers
const currentIstMonth = () => istDateKey(new Date()).slice(0, 7)

/** "2026-11-05T10:00:00+05:30" shown as IST, whatever the browser's time zone. */
function when(iso: string | null | undefined) {
  if (!iso) return "—"
  return new Date(iso).toLocaleString("en-IN", {
    day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit", timeZone: "Asia/Kolkata",
  })
}

function ageOf(iso: string | null): string | null {
  if (!iso) return null
  const hours = (Date.now() - new Date(iso).getTime()) / 3_600_000
  if (hours < 1) return "under an hour ago"
  if (hours < 48) return `${Math.floor(hours)} h ago`
  return `${Math.floor(hours / 24)} days ago`
}

/** "30 hours" / "2 days": for a sentence such as "Shopify data is 30 hours old". */
function ageSpan(iso: string | null): string {
  const hours = iso ? (Date.now() - new Date(iso).getTime()) / 3_600_000 : 0
  if (hours < 48) return `${Math.max(1, Math.floor(hours))} hours`
  return `${Math.floor(hours / 24)} days`
}

const isOld = (iso: string | null, hours = 24) => iso !== null && (Date.now() - new Date(iso).getTime()) / 3_600_000 > hours

function dayLabel(date: string) {
  return new Date(`${date}T00:00:00Z`).toLocaleDateString("en-IN", { weekday: "short", day: "numeric", month: "short", timeZone: "UTC" })
}

function StatusBadge({ status, label }: { status: OrderStatus; label?: string }) {
  return (
    <span className={`inline-flex items-center rounded-md border px-2 py-0.5 text-xs font-medium whitespace-nowrap ${STATUS_TONE[status]}`}>
      {label ?? STATUS_LABEL[status]}
    </span>
  )
}

const num = (n: number) => (n === 0 ? <span className="text-muted-foreground">0</span> : fmt(n))

// ------------------------------------------------------------------------------ month picker
function MonthPicker({
  value, onChange, months,
}: {
  value: string
  onChange: (m: string) => void
  months: CohortMonth[] | undefined
}) {
  const [year, month] = value.split("-").map(Number)
  const thisYear = Number(currentIstMonth().slice(0, 4))
  const years = React.useMemo(() => {
    const seen = new Set<number>([thisYear - 1, thisYear, thisYear + 1, year])
    for (const m of months ?? []) seen.add(Number(m.month.slice(0, 4)))
    return [...seen].sort((a, b) => a - b)
  }, [months, thisYear, year])
  const key = (y: number, m: number) => `${y}-${String(m).padStart(2, "0")}`
  const step = (by: number) => {
    const d = new Date(Date.UTC(year, month - 1 + by, 1))
    onChange(key(d.getUTCFullYear(), d.getUTCMonth() + 1))
  }
  const current = currentIstMonth()
  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-end gap-2">
        <Button type="button" variant="outline" size="icon" aria-label="Previous month" onClick={() => step(-1)}>
          <ChevronLeft className="size-4" />
        </Button>
        <div className="space-y-1">
          <Label htmlFor="cohort-month">Month</Label>
          <select id="cohort-month" aria-label="Month" className={`${SELECT} w-36`} value={month} onChange={(e) => onChange(key(year, Number(e.target.value)))}>
            {MONTH_NAMES.map((name, i) => (
              <option key={name} value={i + 1}>{name}</option>
            ))}
          </select>
        </div>
        <div className="space-y-1">
          <Label htmlFor="cohort-year">Year</Label>
          <select id="cohort-year" aria-label="Year" className={`${SELECT} w-24`} value={year} onChange={(e) => onChange(key(Number(e.target.value), month))}>
            {years.map((y) => (
              <option key={y} value={y}>{y}</option>
            ))}
          </select>
        </div>
        <Button type="button" variant="outline" size="icon" aria-label="Next month" onClick={() => step(1)}>
          <ChevronRight className="size-4" />
        </Button>
        {value === current && <span className="text-muted-foreground pb-2 text-xs">Month in progress</span>}
      </div>
      {months && months.length > 0 && (
        <div className="flex flex-wrap items-center gap-1.5" aria-label="Months with orders">
          <span className="text-muted-foreground text-xs">Months with orders:</span>
          {months.slice(0, 6).map((m) => (
            <Button key={m.month} type="button" size="sm" variant={m.month === value ? "default" : "outline"} aria-pressed={m.month === value} className="h-7 px-2 text-xs" onClick={() => onChange(m.month)}>
              {m.label} · {fmt(m.orders)}
            </Button>
          ))}
        </div>
      )}
    </div>
  )
}

// ------------------------------------------------------------------------------ freshness and coverage
function Freshness({ data }: { data: OrderCohortReport }) {
  const r = data.refresh
  const c = r.coverage
  const warnings: string[] = []
  if (!c.fetched) warnings.push("No Shopify order fetch has been run for this database, so no orders can be shown.")
  else if (!c.covers_start)
    warnings.push(`Shopify orders were fetched only from ${c.covered_from}, so orders placed earlier in this month may be missing.`)
  else if (!c.covers_end)
    warnings.push("This month reaches the day of the last Shopify fetch: orders placed after that fetch are not included yet.")
  if (!r.shiprocket_orders && data.shipments_considered === 0)
    warnings.push("No Shiprocket data covers these orders. Pending/processing and RTO evidence is limited, and parcels the courier has not confirmed stay under Other.")
  if (isOld(r.shopify_orders)) warnings.push(`Shopify data is ${ageSpan(r.shopify_orders)} old. Run the fetch to refresh statuses.`)
  if (r.shiprocket_orders && isOld(r.shiprocket_orders)) warnings.push(`Shiprocket data is ${ageSpan(r.shiprocket_orders)} old.`)
  if (r.shopify_orders && r.shiprocket_orders && new Date(r.shopify_orders).getTime() - new Date(r.shiprocket_orders).getTime() > 6 * 3_600_000)
    warnings.push("Shiprocket data is older than the Shopify data, so a delivery shown by Shopify may not match Shiprocket yet.")

  return (
    <section aria-label="Data freshness" className="bg-card space-y-2 rounded-md border p-3 text-xs">
      <p className="text-muted-foreground">
        Orders placed {when(data.boundaries.start_ist)} to {when(data.boundaries.end_ist)} (IST). {r.note}
      </p>
      <dl className="grid gap-x-6 gap-y-1 sm:grid-cols-2 lg:grid-cols-5">
        {[
          ["Shopify orders refreshed", r.shopify_orders],
          ["Shopify products refreshed", r.shopify_products],
          ["Shiprocket orders refreshed", r.shiprocket_orders],
          ["Shiprocket tracking refreshed", r.shiprocket_tracking],
          ["Report generated", data.generated_at],
        ].map(([label, iso]) => (
          <div key={label as string}>
            <dt className="text-muted-foreground">{label}</dt>
            <dd className="font-medium">
              {iso ? when(iso as string) : "Never"}
              {iso && label !== "Report generated" && <span className="text-muted-foreground font-normal"> ({ageOf(iso as string)})</span>}
            </dd>
          </div>
        ))}
      </dl>
      {warnings.map((w) => (
        <p key={w} role="status" className="flex items-start gap-1.5 text-amber-700 dark:text-amber-400">
          <AlertTriangle className="mt-0.5 size-3.5 shrink-0" /> {w}
        </p>
      ))}
    </section>
  )
}

// ------------------------------------------------------------------------------ order totals
function Totals({
  data, status, onStatus,
}: {
  data: OrderCohortReport
  status: OrderStatus | ""
  onStatus: (s: OrderStatus | "") => void
}) {
  const sum = STATUSES.reduce((n, s) => n + data.statuses[s], 0)
  const sub = data.status_sub
  const lines = (s: OrderStatus): React.ReactNode => {
    if (s === "in_transit" && sub.delivery_attempted) return `${fmt(sub.delivery_attempted)} with a delivery attempt`
    if (s === "rto") {
      const parts = Object.entries(sub.rto).map(([k, n]) => `${fmt(n)} ${RTO_SUB[k] ?? k}`)
      return parts.length ? `Courier-confirmed: ${parts.join(" · ")}` : "Courier-confirmed returns only"
    }
    if (s === "other") {
      const entries = Object.entries(sub.other)
      if (!entries.length) return null
      return (
        <ul className="space-y-0.5">
          {entries.map(([k, n]) => (
            <li key={k} className={k === "unconfirmed_rto" ? "font-medium text-amber-800 dark:text-amber-400" : ""}>
              {fmt(n)} {OTHER_SUB[k] ?? k}
            </li>
          ))}
        </ul>
      )
    }
    if (s === "partially_delivered") return "Some quantity delivered, the rest still open or returned"
    return null
  }
  return (
    <section aria-label="Order totals" className="space-y-3">
      <div className="grid gap-3 lg:grid-cols-4">
        <div className="bg-card rounded-md border p-4 lg:col-span-1">
          <div className="text-muted-foreground text-xs">Orders placed in {data.label}</div>
          <div className="text-3xl font-semibold tabular-nums" aria-label="Total orders placed">{fmt(data.orders_total)}</div>
          <div className="text-muted-foreground mt-1 text-xs">
            {sum === data.orders_total
              ? `The ${STATUSES.length} statuses add up to all ${fmt(sum)} orders.`
              : `Statuses add up to ${fmt(sum)}, not ${fmt(data.orders_total)}: please report this.`}
          </div>
        </div>
        <div className="grid gap-3 sm:grid-cols-3 lg:col-span-3" aria-label="Ordered quantities by unit">
          {UNITS.map((u) => {
            const t = data.unit_totals[u]
            return (
              <div key={u} className="bg-card rounded-md border p-3">
                <div className="text-muted-foreground text-xs">Ordered · {u}</div>
                <div className="text-xl font-semibold tabular-nums">{fmt(t.ordered)} {u}</div>
                <div className="text-muted-foreground mt-1 text-xs tabular-nums">
                  Delivered {fmt(t.delivered)} · Remaining {fmt(t.ordered - t.delivered - t.cancelled)}
                </div>
              </div>
            )
          })}
        </div>
      </div>
      <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-5">
        {STATUSES.map((s) => {
          const active = status === s
          return (
            <button
              key={s}
              type="button"
              aria-pressed={active}
              aria-label={`${STATUS_LABEL[s]}: ${data.statuses[s]} orders`}
              onClick={() => onStatus(active ? "" : s)}
              className={`bg-card flex flex-col items-start justify-start rounded-md border p-3 text-left transition-colors hover:bg-muted/50 focus-visible:ring-2 ${active ? "ring-primary ring-2" : ""}`}
            >
              <StatusBadge status={s} label={s === "rto" ? "RTO (confirmed)" : undefined} />
              <div className="mt-2 text-2xl font-semibold tabular-nums">{fmt(data.statuses[s])}</div>
              <div className="text-muted-foreground text-xs">
                {data.orders_total ? `${((data.statuses[s] / data.orders_total) * 100).toFixed(1)}% of orders` : "—"}
              </div>
              {lines(s) && <div className="text-muted-foreground mt-1.5 text-xs">{lines(s)}</div>}
            </button>
          )
        })}
      </div>
    </section>
  )
}

// ------------------------------------------------------------------------------ products
/** Each unit on its own: a category can hold products counted in different units. */
function unitSums(products: CohortProduct[], pick: (p: CohortProduct) => number) {
  const by: Partial<Record<CohortUnit, number>> = {}
  for (const p of products) by[p.unit] = (by[p.unit] ?? 0) + pick(p)
  return UNITS.filter((u) => by[u] !== undefined).map((u) => `${fmt(by[u] ?? 0)} ${u}`).join(" · ")
}

function BucketCells({ row }: { row: CohortProduct | CohortProduct["skus"][number] }) {
  return (
    <>
      {BUCKET_COLUMNS.map(({ key }) => (
        <TableCell key={key} className="text-right tabular-nums">
          {num(row[key])}
          {key === "in_transit" && row.delivery_attempted > 0 && (
            <div className="text-muted-foreground text-[0.65rem]">{fmt(row.delivery_attempted)} attempted</div>
          )}
          {key === "other" && row.unconfirmed_rto > 0 && (
            <div className="text-[0.65rem] text-amber-700 dark:text-amber-400">{fmt(row.unconfirmed_rto)} unconfirmed RTO</div>
          )}
        </TableCell>
      ))}
    </>
  )
}

function ProductRows({ product }: { product: CohortProduct }) {
  const [open, setOpen] = React.useState(false)
  return (
    <>
      <TableRow>
        <TableCell>
          <button type="button" aria-expanded={open} aria-label={`${product.name} SKU breakdown`} onClick={() => setOpen((o) => !o)} className="flex items-center gap-1.5 text-left font-medium">
            {open ? <ChevronDown className="size-4 shrink-0" /> : <ChevronRight className="size-4 shrink-0" />}
            {product.name}
            <span className="text-muted-foreground text-xs font-normal">({product.unit})</span>
          </button>
        </TableCell>
        <TableCell className="text-right font-medium tabular-nums">{num(product.ordered)}</TableCell>
        <BucketCells row={product} />
      </TableRow>
      {open &&
        product.skus.map((s) => (
          <TableRow key={s.sku} className="bg-muted/30">
            <TableCell className="pl-9">
              <div className="font-mono text-xs">{s.sku}</div>
              <div className="text-muted-foreground text-xs">
                {fmt(s.packs_ordered)} pack{s.packs_ordered === 1 ? "" : "s"} × {s.units_per_pack} {product.unit} = {fmt(s.ordered)} {product.unit}
              </div>
            </TableCell>
            <TableCell className="text-right tabular-nums">{num(s.ordered)}</TableCell>
            <BucketCells row={s} />
          </TableRow>
        ))}
    </>
  )
}

function Products({ categories }: { categories: CohortCategory[] }) {
  return (
    <section aria-label="Product-wise quantities" className="space-y-3">
      <div>
        <h2 className="text-base font-semibold">Product-wise quantities</h2>
        <p className="text-muted-foreground text-xs">
          IMS units from the verified SKU conversions. Outer, Bottle and Jar are never added together. Open a product for its SKUs.
        </p>
      </div>
      {categories.map((c) => (
        <div key={c.category} role="region" aria-label={c.category} className="bg-card overflow-hidden rounded-md border">
          <div className="bg-muted/40 flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-sm">
            <span className="font-semibold">{c.category} <span className="text-muted-foreground font-normal">· {c.products.length} products</span></span>
            <span className="text-muted-foreground text-xs">
              Ordered {unitSums(c.products, (p) => p.ordered)} · Delivered {unitSums(c.products, (p) => p.delivered)}
            </span>
          </div>
          <div className="overflow-x-auto">
            {/* Fixed column widths so the three category tables line up. */}
            <Table className="min-w-[66rem] table-fixed">
              <TableHeader>
                <TableRow>
                  <TableHead className="w-[13rem]">Product</TableHead>
                  <TableHead className="w-[5rem] text-right">Ordered</TableHead>
                  {BUCKET_COLUMNS.map((b) => (
                    <TableHead key={b.key} className={`${b.key === "other" ? "w-[10rem]" : "w-[5.5rem]"} text-right whitespace-normal`}>
                      {b.label}
                    </TableHead>
                  ))}
                </TableRow>
              </TableHeader>
              <TableBody>
                {c.products.map((p) => (
                  <ProductRows key={p.name} product={p} />
                ))}
              </TableBody>
            </Table>
          </div>
        </div>
      ))}
    </section>
  )
}

// ------------------------------------------------------------------------------ daily breakdown
function Daily({ days, selected, onPick, total }: { days: CohortDay[]; selected: string; onPick: (d: string) => void; total: number }) {
  const sums = STATUSES.reduce((acc, s) => ({ ...acc, [s]: days.reduce((n, d) => n + d[s], 0) }), {} as Record<OrderStatus, number>)
  const placed = days.reduce((n, d) => n + d.orders, 0)
  return (
    <section aria-label="Date-wise order breakdown" className="space-y-2">
      <div>
        <h2 className="text-base font-semibold">Date-wise breakdown (by order placement date)</h2>
        <p className="text-muted-foreground text-xs">
          Each row is the orders placed that day, with where they stand now. Select a date to filter the order details.
        </p>
      </div>
      <div className="bg-card overflow-x-auto rounded-md border">
        <Table className="min-w-[48rem]">
          <TableHeader>
            <TableRow>
              <TableHead>Order date</TableHead>
              <TableHead className="text-right">Placed</TableHead>
              {STATUSES.map((s) => (
                <TableHead key={s} className="text-right">{s === "partially_delivered" ? "Partial" : STATUS_LABEL[s].replace(" / unclassified", "")}</TableHead>
              ))}
            </TableRow>
          </TableHeader>
          <TableBody>
            {days.map((d) => (
              <TableRow key={d.date} data-state={selected === d.date ? "selected" : undefined} className={d.orders === 0 ? "text-muted-foreground" : ""}>
                <TableCell>
                  <button type="button" aria-pressed={selected === d.date} aria-label={`Orders placed on ${dayLabel(d.date)}`} onClick={() => onPick(selected === d.date ? "" : d.date)} className="text-primary underline-offset-2 hover:underline">
                    {dayLabel(d.date)}
                  </button>
                </TableCell>
                <TableCell className="text-right font-medium tabular-nums">{num(d.orders)}</TableCell>
                {STATUSES.map((s) => (
                  <TableCell key={s} className="text-right tabular-nums">{num(d[s])}</TableCell>
                ))}
              </TableRow>
            ))}
            <TableRow className="bg-muted/40 font-semibold">
              <TableCell>Month total</TableCell>
              <TableCell className="text-right tabular-nums">{fmt(placed)}</TableCell>
              {STATUSES.map((s) => (
                <TableCell key={s} className="text-right tabular-nums">{fmt(sums[s])}</TableCell>
              ))}
            </TableRow>
          </TableBody>
        </Table>
      </div>
      <p className="text-muted-foreground text-xs">
        {placed === total ? `The daily rows add up to all ${fmt(total)} orders.` : `Daily rows add up to ${fmt(placed)}, not ${fmt(total)}: please report this.`}
      </p>
    </section>
  )
}

// ------------------------------------------------------------------------------ order details
function OrderDetail({ order }: { order: OrderCohortReport["orders"]["rows"][number] }) {
  return (
    <div className="space-y-3 p-3">
      <div className="overflow-x-auto">
        <Table className="min-w-[44rem]" aria-label={`Items of order ${order.order_number}`}>
          <TableHeader>
            <TableRow>
              <TableHead>Product</TableHead>
              <TableHead>SKU</TableHead>
              <TableHead className="text-right">Packs ordered</TableHead>
              <TableHead className="text-right">Ordered qty</TableHead>
              <TableHead className="text-right">Delivered</TableHead>
              <TableHead className="text-right">Remaining</TableHead>
              <TableHead>Status</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {order.lines.map((l, i) => (
              <TableRow key={`${l.sku}-${i}`}>
                <TableCell className="max-w-64 whitespace-normal">{l.product}</TableCell>
                <TableCell className="font-mono text-xs">{l.sku || "—"}</TableCell>
                <TableCell className="text-right tabular-nums">{fmt(l.ordered_packs)}</TableCell>
                <TableCell className="text-right tabular-nums">
                  {l.mapped ? `${fmt(l.ordered_units ?? 0)} ${l.unit} (${l.units_per_pack} per pack)` : <span className="text-amber-700 dark:text-amber-400">no IMS conversion</span>}
                </TableCell>
                <TableCell className="text-right tabular-nums">{l.mapped ? `${fmt(l.delivered_units ?? 0)} ${l.unit}` : `${fmt(l.delivered_packs)} packs`}</TableCell>
                <TableCell className="text-right tabular-nums">{l.mapped ? `${fmt(l.remaining_units ?? 0)} ${l.unit}` : `${fmt(l.remaining_packs)} packs`}</TableCell>
                <TableCell><StatusBadge status={l.status} /></TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </div>
      {order.fulfilments.length > 0 ? (
        <div className="overflow-x-auto">
          <Table className="min-w-[40rem]" aria-label={`Shipments of order ${order.order_number}`}>
            <TableHeader>
              <TableRow>
                <TableHead>AWB</TableHead>
                <TableHead>Shopify</TableHead>
                <TableHead>Shiprocket</TableHead>
                <TableHead>Counted as</TableHead>
                <TableHead>Source</TableHead>
                <TableHead>Delivered</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {order.fulfilments.map((f, i) => (
                <TableRow key={`${f.awbs.join(",")}-${i}`}>
                  <TableCell className="font-mono text-xs">{f.awbs.join(", ") || "no AWB"}</TableCell>
                  <TableCell>{f.shopify_status || "—"}</TableCell>
                  <TableCell>{f.shiprocket_status ?? "no record"}</TableCell>
                  <TableCell>
                    <StatusBadge status={(f.bucket === "delivered" ? "delivered" : f.bucket) as OrderStatus} label={f.sub ? `${STATUS_LABEL[f.bucket as OrderStatus]} · ${f.sub.replace(/_/g, " ")}` : undefined} />
                  </TableCell>
                  <TableCell>{f.source}</TableCell>
                  <TableCell>{when(f.delivered_at)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      ) : (
        <p className="text-muted-foreground text-xs">No Shopify fulfilment yet.</p>
      )}
      {order.exceptions.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {order.exceptions.map((e) => (
            <span key={e} className="rounded-md border border-amber-500/50 bg-amber-500/10 px-2 py-0.5 text-xs text-amber-800 dark:text-amber-400">{e}</span>
          ))}
        </div>
      )}
    </div>
  )
}

function OrderRow({ order }: { order: OrderCohortReport["orders"]["rows"][number] }) {
  const [open, setOpen] = React.useState(false)
  const units = UNITS.map((u) => {
    const n = order.lines.filter((l) => l.unit === u).reduce((s, l) => s + (l.ordered_units ?? 0), 0)
    return n ? `${fmt(n)} ${u}` : null
  }).filter(Boolean)
  const subs = order.status_sub.map((s) => OTHER_SUB[s] ?? s.replace(/_/g, " "))
  return (
    <>
      <TableRow>
        <TableCell>
          <button type="button" aria-expanded={open} aria-label={`Order ${order.order_number} details`} onClick={() => setOpen((o) => !o)} className="flex items-center gap-1.5 font-medium">
            {open ? <ChevronDown className="size-4" /> : <ChevronRight className="size-4" />} {order.order_number}
          </button>
        </TableCell>
        <TableCell className="whitespace-nowrap">{when(order.placed_at)}</TableCell>
        <TableCell>
          <StatusBadge status={order.status} />
          {subs.length > 0 && <div className="text-muted-foreground mt-0.5 text-[0.65rem]">{subs.join(", ")}</div>}
        </TableCell>
        <TableCell className="text-xs">{order.status_source}</TableCell>
        <TableCell className="text-xs whitespace-nowrap">{when(order.last_update)}</TableCell>
        <TableCell className="text-xs">{order.lines.length} line{order.lines.length === 1 ? "" : "s"}{units.length ? ` · ${units.join(" · ")}` : ""}</TableCell>
      </TableRow>
      {open && (
        <TableRow className="bg-muted/20 hover:bg-muted/20">
          <TableCell colSpan={6} className="p-0 whitespace-normal">
            <OrderDetail order={order} />
          </TableCell>
        </TableRow>
      )}
    </>
  )
}

interface Filters {
  q: string
  product: string
  sku: string
  status: OrderStatus | ""
  date: string
  exceptionQ: string
}

function Orders({
  data, filters, set, page, setPage, products, loading,
}: {
  data: OrderCohortReport
  filters: Filters
  set: (patch: Partial<Filters>) => void
  page: number
  setPage: (p: number) => void
  products: string[]
  loading: boolean
}) {
  const o = data.orders
  const pages = Math.max(1, Math.ceil(o.total / o.page_size))
  const first = o.total ? (o.page - 1) * o.page_size + 1 : 0
  const active = Boolean(filters.q || filters.product || filters.sku || filters.status || filters.date)
  const [from, to] = [data.boundaries.start_ist.slice(0, 10), data.boundaries.end_ist.slice(0, 10)]
  return (
    <section aria-label="Order details" className="space-y-2">
      <div>
        <h2 className="text-base font-semibold">Individual order details</h2>
        <p className="text-muted-foreground text-xs">
          Every order placed in {data.label}. Filters change this list and the Excel sheet, not the totals above.
        </p>
      </div>
      <div className="bg-card flex flex-wrap items-end gap-3 rounded-md border p-3">
        <div className="space-y-1">
          <Label htmlFor="oc-q">Order number</Label>
          <Input id="oc-q" aria-label="Search orders by order number" className="w-40" placeholder="e.g. AWL113" value={filters.q} onChange={(e) => set({ q: e.target.value })} />
        </div>
        <div className="space-y-1">
          <Label htmlFor="oc-product">Product</Label>
          <select id="oc-product" aria-label="Filter by product" className={`${SELECT} w-52`} value={filters.product} onChange={(e) => set({ product: e.target.value })}>
            <option value="">All products</option>
            {products.map((p) => (
              <option key={p} value={p}>{p}</option>
            ))}
          </select>
        </div>
        <div className="space-y-1">
          <Label htmlFor="oc-sku">SKU</Label>
          <Input id="oc-sku" aria-label="Filter by SKU" className="w-36" placeholder="e.g. AW-HM-PN" value={filters.sku} onChange={(e) => set({ sku: e.target.value })} />
        </div>
        <div className="space-y-1">
          <Label htmlFor="oc-status">Status</Label>
          <select id="oc-status" aria-label="Filter by status" className={`${SELECT} w-44`} value={filters.status} onChange={(e) => set({ status: e.target.value as OrderStatus | "" })}>
            <option value="">All statuses</option>
            {STATUSES.map((s) => (
              <option key={s} value={s}>{STATUS_LABEL[s]}</option>
            ))}
          </select>
        </div>
        <div className="space-y-1">
          <Label htmlFor="oc-date">Order date</Label>
          <Input id="oc-date" aria-label="Filter by order date" type="date" className="w-40" min={from} max={to} value={filters.date} onChange={(e) => set({ date: e.target.value })} />
        </div>
        {active && (
          <Button type="button" variant="ghost" onClick={() => set({ q: "", product: "", sku: "", status: "", date: "" })}>
            <X className="size-4" /> Clear filters
          </Button>
        )}
      </div>
      <div className="text-muted-foreground flex flex-wrap items-center justify-between gap-2 text-xs" aria-live="polite">
        <span>
          {o.total === 0 ? "No orders match these filters." : `Showing ${fmt(first)}–${fmt(first + o.rows.length - 1)} of ${fmt(o.total)} order${o.total === 1 ? "" : "s"}`}
          {active && <> (filtered from {fmt(data.orders_total)})</>}
        </span>
        {loading && <span>Updating…</span>}
      </div>
      {o.rows.length > 0 && (
        <div className="bg-card overflow-x-auto rounded-md border">
          <Table className="min-w-[52rem]" aria-label="Orders placed in the month">
            <TableHeader>
              <TableRow>
                <TableHead>Order</TableHead>
                <TableHead>Placed (IST)</TableHead>
                <TableHead>Status</TableHead>
                <TableHead>Status source</TableHead>
                <TableHead title="A delivered order shows its delivery time; otherwise the latest time its status was checked. Statuses are as of the last fetch, not live.">
                  Last status update
                </TableHead>
                <TableHead>Items</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {o.rows.map((order) => (
                <OrderRow key={order.order_number} order={order} />
              ))}
            </TableBody>
          </Table>
        </div>
      )}
      {pages > 1 && (
        <div className="flex items-center justify-end gap-2">
          <Button type="button" variant="outline" size="sm" disabled={page <= 1} onClick={() => setPage(page - 1)}>Previous</Button>
          <span className="text-muted-foreground text-xs">Page {page} of {pages}</span>
          <Button type="button" variant="outline" size="sm" disabled={page >= pages} onClick={() => setPage(page + 1)}>Next</Button>
        </div>
      )}
    </section>
  )
}

// ------------------------------------------------------------------------------ data exceptions
const UNCONFIRMED = "RTO not confirmed by courier"
const CONFLICT = "Conflicting"

function Exceptions({ data, value, onChange }: { data: OrderCohortReport; value: string; onChange: (v: string) => void }) {
  const ex = data.exceptions
  return (
    <section aria-label="Data exceptions" className="space-y-2">
      <div>
        <h2 className="text-base font-semibold">Data exceptions</h2>
        <p className="text-muted-foreground text-xs">
          Records the data cannot settle. They are never dropped: each row says how it is counted. Unconfirmed RTO is not confirmed RTO.
        </p>
      </div>
      <div className="flex flex-wrap items-center gap-1.5" aria-label="Exception reasons">
        {ex.reasons.map((r) => (
          <Button key={r.reason} type="button" size="sm" variant={value === r.reason ? "default" : "outline"} aria-pressed={value === r.reason} className="h-auto min-h-7 py-1 text-xs whitespace-normal" onClick={() => onChange(value === r.reason ? "" : r.reason)}>
            {r.reason} · {fmt(r.rows)}
          </Button>
        ))}
      </div>
      <div className="flex flex-wrap items-end gap-3">
        <div className="space-y-1">
          <Label htmlFor="oc-ex">Search exceptions</Label>
          <Input id="oc-ex" aria-label="Search data exceptions" className="w-72" placeholder="Order, SKU, product or reason" value={value} onChange={(e) => onChange(e.target.value)} />
        </div>
        <span className="text-muted-foreground pb-2 text-xs">
          {ex.total === 0 ? "No exceptions" : `${fmt(ex.total)} exception row${ex.total === 1 ? "" : "s"}${ex.rows.length < ex.total ? ` (first ${fmt(ex.rows.length)} shown; the Excel file has all)` : ""}`}
        </span>
      </div>
      {ex.rows.length > 0 && (
        <div className="bg-card overflow-x-auto rounded-md border">
          <Table className="min-w-[56rem]" aria-label="Data exceptions">
            <TableHeader>
              <TableRow>
                <TableHead>Order</TableHead>
                <TableHead>SKU</TableHead>
                <TableHead>Product</TableHead>
                <TableHead className="text-right">Packs</TableHead>
                <TableHead>Reason</TableHead>
                <TableHead>Detail</TableHead>
                <TableHead>How it is counted</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {ex.rows.map((x, i) => (
                <TableRow key={`${x.order_number}-${x.sku}-${x.reason}-${i}`}>
                  <TableCell className="font-medium">{x.order_number}</TableCell>
                  <TableCell className="font-mono text-xs">{x.sku || "—"}</TableCell>
                  <TableCell className="max-w-56 whitespace-normal">{x.product_name || "—"}</TableCell>
                  <TableCell className="text-right tabular-nums">{fmt(x.quantity)}</TableCell>
                  <TableCell className="max-w-72 whitespace-normal">
                    <span className={x.reason === UNCONFIRMED || x.reason.startsWith(CONFLICT) ? "font-medium text-amber-800 dark:text-amber-400" : ""}>{x.reason}</span>
                  </TableCell>
                  <TableCell className="text-muted-foreground max-w-64 text-xs whitespace-normal">{x.detail || "—"}</TableCell>
                  <TableCell className="text-xs whitespace-normal">{x.treatment}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      )}
    </section>
  )
}

// ------------------------------------------------------------------------------ the view
const EMPTY: Filters = { q: "", product: "", sku: "", status: "", date: "", exceptionQ: "" }

export function MonthlyCohortReport({ switcher }: { switcher: React.ReactNode }) {
  const monthsQuery = useCohortMonths()
  const [picked, setPicked] = React.useState<string | null>(null)
  const [filters, setFilters] = React.useState<Filters>(EMPTY)
  const [page, setPage] = React.useState(1)
  const [downloading, setDownloading] = React.useState(false)

  // The newest month that has orders, else the current month.
  const waiting = picked === null && monthsQuery.isLoading
  const month = picked ?? monthsQuery.data?.[0]?.month ?? currentIstMonth()
  // Typing waits a moment before it asks the server; clearing a box applies at once.
  const typedQ = useDebounced(filters.q)
  const typedSku = useDebounced(filters.sku)
  const typedEx = useDebounced(filters.exceptionQ)
  const dq = filters.q ? typedQ : ""
  const dsku = filters.sku ? typedSku : ""
  const dex = filters.exceptionQ ? typedEx : ""

  const query: CohortQuery = {
    month,
    q: dq,
    product: filters.product,
    sku: dsku,
    status: filters.status || undefined,
    date: filters.date,
    exception_q: dex,
    page,
    page_size: PAGE_SIZE,
  }
  const result = useOrderCohort(query, !waiting)

  const set = (patch: Partial<Filters>) => {
    setFilters((f) => ({ ...f, ...patch }))
    if (!("exceptionQ" in patch)) setPage(1)
  }
  const choose = (m: string) => {
    setPicked(m)
    setFilters(EMPTY)
    setPage(1)
  }

  async function download() {
    setDownloading(true)
    try {
      await downloadOrderCohort({ ...query, page: undefined, page_size: undefined })
    } catch (e) {
      toast.error(getApiErrorMessage(e))
    } finally {
      setDownloading(false)
    }
  }

  return (
    <div className="space-y-5">
      <PageHeader
        title="Delivered & RTO Products"
        description="Every Shopify order placed in a month, with where it stands now and its product-wise IMS quantities. The month is fixed by the order placement date (IST); statuses are as of the last Shopify and Shiprocket fetch."
        actions={
          <Button onClick={download} disabled={downloading || waiting}>
            <Download className="size-4" /> {downloading ? "Preparing…" : "Cohort Excel"}
          </Button>
        }
      />
      {switcher}
      <div className="bg-card rounded-md border p-3">
        <MonthPicker value={month} onChange={choose} months={monthsQuery.data} />
      </div>
      <QueryStates isLoading={waiting || result.isLoading} isError={result.isError} error={result.error} data={result.data} onRetry={() => result.refetch()} skeletonRows={8}>
        {(data) => (
          <div className="space-y-6">
            <Freshness data={data} />
            {data.orders_total === 0 ? (
              <div role="status" className="bg-card text-muted-foreground rounded-md border p-6 text-center text-sm">
                No orders were placed in {data.label} in the stored Shopify data.
                {!data.refresh.coverage.fetched || !data.refresh.coverage.covers_start
                  ? " The Shopify fetch does not cover this month, so orders may exist that have not been fetched."
                  : ""}
              </div>
            ) : (
              <>
                <Totals data={data} status={filters.status} onStatus={(s) => set({ status: s })} />
                <Products categories={data.categories} />
                <Daily days={data.daily} selected={filters.date} onPick={(d) => set({ date: d })} total={data.orders_total} />
                <Orders data={data} filters={filters} set={set} page={page} setPage={setPage} products={data.categories.flatMap((c) => c.products.map((p) => p.name))} loading={result.isFetching} />
                <Exceptions data={data} value={filters.exceptionQ} onChange={(v) => set({ exceptionQ: v })} />
              </>
            )}
          </div>
        )}
      </QueryStates>
    </div>
  )
}
