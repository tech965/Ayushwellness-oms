"use client"

import * as React from "react"
import Link from "next/link"
import { AlertTriangle, CheckCircle2, PackageX } from "lucide-react"
import {
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  ComposedChart,
  Line,
  Pie,
  PieChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts"

import { fmt, WarehouseBadge } from "@/components/ims/common"
import { Badge } from "@/components/ui/badge"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import type { BalancePeriod, ImsAnalytics, Metric } from "@/types/ims-analytics"

import { BarList, ChartCard, ChartNotice, ChartTooltip, Legend, periodLabel, shortDate, show, useAnimate } from "./shared"

const axis = { tick: { fontSize: 11, fill: "var(--muted-foreground)" }, tickLine: false, axisLine: false } as const

type Column = { key: keyof BalancePeriod; label: string }

/** Y-axis title: what the numbers are counted in. */
const yTitle = (unit: string) => ({ value: unit || "Quantity", angle: -90, position: "insideLeft", offset: 12, fontSize: 11, fill: "var(--muted-foreground)" }) as const

function PeriodTable({ periods, columns }: { periods: BalancePeriod[]; columns: Column[] }) {
  return (
    <Table>
      <TableHeader>
        <TableRow>
          <TableHead>Period</TableHead>
          {columns.map((c) => (
            <TableHead key={c.key} className="text-right">{c.label}</TableHead>
          ))}
        </TableRow>
      </TableHeader>
      <TableBody>
        {periods.map((p) => (
          <TableRow key={p.start}>
            <TableCell className="whitespace-nowrap">{periodLabel(p)}</TableCell>
            {columns.map((c) => (
              <TableCell key={c.key} className="text-right tabular-nums">
                {p.has_data ? show(p[c.key] as number | null, c.key === "opening" ? "No earlier record" : "Not recorded") : "No record"}
              </TableCell>
            ))}
          </TableRow>
        ))}
      </TableBody>
    </Table>
  )
}

function chartData(periods: BalancePeriod[]) {
  return periods.map((p) => ({ ...p, label: periodLabel(p), tick: shortDate(p.start) }))
}

export function MovementChart({ data, unit }: { data: ImsAnalytics; unit: string }) {
  const animate = useAnimate()
  const balance = data.balance
  const rows = chartData(balance.periods)
  const outwardKnown = balance.periods.some((p) => p.outward !== null)
  const bars = (
    a: { key: string; name: string; color: string },
    b: { key: string; name: string; color: string },
    height: string
  ) => (
    <div className={`${height} w-full`}>
      <ResponsiveContainer width="100%" height="100%">
        <BarChart data={rows} barGap={2} margin={{ top: 4, right: 4, left: -8, bottom: 0 }}>
          <CartesianGrid stroke="var(--viz-grid)" vertical={false} />
          <XAxis dataKey="tick" minTickGap={16} {...axis} />
          <YAxis allowDecimals={false} {...axis} label={yTitle(unit)} />
          <Tooltip cursor={{ fill: "var(--muted)", opacity: 0.4 }} content={<ChartTooltip unit={unit} />} labelFormatter={(_, p) => p?.[0]?.payload?.label} />
          {[a, b].map((s) => (
            <Bar key={s.key} dataKey={s.key} name={s.name} fill={s.color} radius={[4, 4, 0, 0]} maxBarSize={22} isAnimationActive={animate} animationDuration={450} />
          ))}
        </BarChart>
      </ResponsiveContainer>
    </div>
  )
  return (
    <ChartCard
      title="Inventory movement"
      description="Stock received and dispatched, from the inventory ledger. Adjustments are shown separately; transfers and opening loads are in the table."
      table={
        balance.available ? (
          <PeriodTable
            periods={balance.periods}
            columns={[
              { key: "inward", label: "Inward" },
              { key: "outward", label: "Outward" },
              { key: "adjustments_in", label: "Adj. added" },
              { key: "adjustments_out", label: "Adj. removed" },
              { key: "transfers_in", label: "Transfer in" },
              { key: "transfers_out", label: "Transfer out" },
              { key: "opening_loaded", label: "Opening loaded" },
            ]}
          />
        ) : null
      }
    >
      {!balance.available ? (
        <ChartNotice title="No historical data available" reason={balance.reason} />
      ) : (
        <>
          <Legend items={[{ label: "Inward", color: "var(--viz-inward)" }, { label: "Outward", color: "var(--viz-outward)" }]} />
          {!outwardKnown && (
            <p className="text-muted-foreground text-xs">
              Outward is not recorded for this range: customer dispatches reach the ledger only through shipment automation. It is not zero, and it is not sales volume.
            </p>
          )}
          {bars(
            { key: "inward", name: "Inward", color: "var(--viz-inward)" },
            { key: "outward", name: "Outward", color: "var(--viz-outward)" },
            "h-64"
          )}
          <div className="space-y-2 border-t pt-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h3 className="text-sm font-medium">Adjustments</h3>
              <Legend items={[{ label: "Added", color: "var(--viz-inward)" }, { label: "Removed", color: "var(--viz-outward)" }]} />
            </div>
            {bars(
              { key: "adjustments_in", name: "Adjustments added", color: "var(--viz-inward)" },
              { key: "adjustments_out", name: "Adjustments removed", color: "var(--viz-outward)" },
              "h-36"
            )}
          </div>
        </>
      )}
    </ChartCard>
  )
}

export function BalanceTrend({ data, unit }: { data: ImsAnalytics; unit: string }) {
  const animate = useAnimate()
  const { balance } = data
  const t = balance.totals
  return (
    <ChartCard
      title="Inventory balance trend"
      description="Opening, inward, outward and closing for each period (IST). Each opening equals the previous closing."
      table={
        balance.available ? (
          <PeriodTable
            periods={balance.periods}
            columns={[
              { key: "opening", label: "Opening" },
              { key: "inward", label: "Inward" },
              { key: "outward", label: "Outward" },
              { key: "closing", label: "Closing" },
            ]}
          />
        ) : null
      }
    >
      {!balance.available || !t ? (
        <ChartNotice title="No historical data available" reason={balance.reason} />
      ) : (
        <>
          <dl className="grid grid-cols-2 gap-3 sm:grid-cols-4" aria-label="Range totals">
            {[
              ["Opening", show(t.opening, "No earlier record")],
              ["Inward", show(t.inward)],
              ["Outward", show(t.outward)],
              ["Closing", show(t.closing)],
            ].map(([label, value]) => (
              <div key={label} className="bg-muted/40 rounded-md px-3 py-2">
                <dt className="text-muted-foreground text-xs">{label}</dt>
                <dd className="text-lg font-semibold">{value}</dd>
              </div>
            ))}
          </dl>
          <p className="text-muted-foreground text-xs">
            Closing = opening + inward − outward + adjustments ({fmt(t.adjustments_in ?? 0)} added, {fmt(t.adjustments_out ?? 0)} removed) + transfers ({fmt(t.transfers_in ?? 0)} in, {fmt(t.transfers_out ?? 0)} out) + opening loads ({fmt(t.opening_loaded ?? 0)}).
            {balance.history && ` Recorded stock movements for these products: ${fmt(balance.history.inward)} in, ${fmt(balance.history.outward)} out (all movement types).`}
          </p>
          <Legend
            items={[
              { label: "Inward", color: "var(--viz-inward)" },
              { label: "Outward", color: "var(--viz-outward)" },
              { label: "Closing", color: "var(--viz-closing)" },
              { label: "Opening", color: "var(--viz-opening)", dashed: true },
            ]}
          />
          <div className="h-72 w-full">
            <ResponsiveContainer width="100%" height="100%">
              <ComposedChart data={chartData(balance.periods)} barGap={2} margin={{ top: 8, right: 8, left: -8, bottom: 0 }}>
                <CartesianGrid stroke="var(--viz-grid)" vertical={false} />
                <XAxis dataKey="tick" minTickGap={16} {...axis} />
                <YAxis allowDecimals={false} {...axis} label={yTitle(unit)} />
                <Tooltip content={<ChartTooltip unit={unit} />} labelFormatter={(_, p) => p?.[0]?.payload?.label} />
                <Bar dataKey="inward" name="Inward" fill="var(--viz-inward)" radius={[4, 4, 0, 0]} maxBarSize={18} isAnimationActive={animate} />
                <Bar dataKey="outward" name="Outward" fill="var(--viz-outward)" radius={[4, 4, 0, 0]} maxBarSize={18} isAnimationActive={animate} />
                {/* connectNulls stays off: a gap is a gap, not a value. */}
                <Line dataKey="opening" name="Opening" stroke="var(--viz-opening)" strokeWidth={2} strokeDasharray="5 4" dot={false} isAnimationActive={animate} />
                <Line dataKey="closing" name="Closing" stroke="var(--viz-closing)" strokeWidth={2} dot={rows(balance.periods)} isAnimationActive={animate} />
              </ComposedChart>
            </ResponsiveContainer>
          </div>
        </>
      )}
    </ChartCard>
  )
}

/** Point markers only when there are few enough to read. */
function rows(periods: BalancePeriod[]) {
  return periods.length <= 31 ? { r: 3 } : false
}

const HEALTH = [
  { key: "healthy", label: "Healthy", color: "var(--viz-good)", icon: CheckCircle2 },
  { key: "low_stock", label: "Low stock", color: "var(--viz-warning)", icon: AlertTriangle },
  { key: "out_of_stock", label: "Out of stock", color: "var(--viz-critical)", icon: PackageX },
] as const

export function StockHealthDonut({ data }: { data: ImsAnalytics }) {
  const animate = useAnimate()
  const { health } = data
  const total = health.healthy + health.low_stock + health.out_of_stock
  const slices = HEALTH.map((h) => ({ ...h, value: health[h.key] }))
  return (
    <ChartCard title="Stock health" description="Number of products (not quantities), as of now. The date range does not apply.">
      {!health.available ? (
        <ChartNotice title="No products with recorded stock to classify" reason={health.reason} />
      ) : (
        <div className="flex flex-col items-center gap-4 sm:flex-row">
          <div className="relative h-48 w-48 shrink-0" role="img" aria-label={`Stock health: ${health.healthy} healthy, ${health.low_stock} low stock, ${health.out_of_stock} out of stock`}>
            <ResponsiveContainer width="100%" height="100%">
              <PieChart>
                <Pie data={slices.filter((s) => s.value > 0)} dataKey="value" nameKey="label" innerRadius="68%" outerRadius="94%" paddingAngle={2} stroke="var(--card)" strokeWidth={2} isAnimationActive={animate} animationDuration={500}>
                  {slices.filter((s) => s.value > 0).map((s) => (
                    <Cell key={s.key} fill={s.color} />
                  ))}
                </Pie>
                <Tooltip content={<ChartTooltip unit="products" />} />
              </PieChart>
            </ResponsiveContainer>
            <div className="pointer-events-none absolute inset-0 flex flex-col items-center justify-center">
              <span className="text-2xl font-semibold">{fmt(total)}</span>
              <span className="text-muted-foreground text-xs">products</span>
            </div>
          </div>
          <ul className="w-full space-y-2">
            {slices.map((s) => (
              <li key={s.key} className="flex items-center gap-2 text-sm">
                <s.icon className="size-4 shrink-0" style={{ color: s.color }} aria-hidden />
                <span>{s.label}</span>
                <span className="ml-auto tabular-nums">
                  <strong>{fmt(s.value)}</strong>
                  <span className="text-muted-foreground ml-2 text-xs">{Math.round((s.value / total) * 100)}%</span>
                </span>
              </li>
            ))}
          </ul>
        </div>
      )}
      {(health.no_history > 0 || health.no_threshold > 0) && (
        <p className="text-muted-foreground text-xs">
          Not classified: {health.no_history > 0 && `${fmt(health.no_history)} with no stock ever recorded`}
          {health.no_history > 0 && health.no_threshold > 0 && "; "}
          {health.no_threshold > 0 && `${fmt(health.no_threshold)} with stock but no low-stock threshold`}.
        </p>
      )}
    </ChartCard>
  )
}

export function WarehouseComparison({ data, unit }: { data: ImsAnalytics; unit: string }) {
  const { warehouses, filters } = data
  return (
    <ChartCard
      title="Warehouse comparison"
      description={`Available stock at the end of ${shortDate(filters.date_to)}, one unit only. Warehouse 402 is highlighted.`}
    >
      {!warehouses.available ? (
        <ChartNotice title="No stock recorded in any warehouse" reason={warehouses.reason} />
      ) : (
        <BarList
          unit={unit}
          rows={warehouses.rows.map((w) => ({
            key: w.id,
            value: w.quantity,
            emphasis: w.highlight,
            dim: w.selected === false,
            label: (
              <span className="inline-flex items-center gap-2">
                <WarehouseBadge code={w.code} />
                <span className="truncate">{w.name}</span>
                {w.highlight && <Badge variant="outline" className="border-primary text-[0.65rem]">Dispatch warehouse</Badge>}
              </span>
            ),
          }))}
        />
      )}
    </ChartCard>
  )
}

export function CategoryStock({ data, unit }: { data: ImsAnalytics; unit: string }) {
  const { category_stock: c } = data
  return (
    <ChartCard
      title="Stock by category"
      description={`Stock on hand per category${unit ? `, counted in ${unit}` : ""}. Other units are never added in.`}
    >
      {!c.available ? (
        <ChartNotice title="No stock on hand" reason={c.reason} />
      ) : (
        <BarList
          unit={unit}
          rows={c.rows.map((r) => ({
            key: r.category,
            value: r.quantity,
            label: (
              <span className="inline-flex items-center gap-2">
                <span className="truncate">{r.category}</span>
                <span className="text-muted-foreground text-xs">{r.products} product{r.products === 1 ? "" : "s"}</span>
              </span>
            ),
          }))}
        />
      )}
    </ChartCard>
  )
}

export function TopProducts({ data, unit }: { data: ImsAnalytics; unit: string }) {
  return (
    <div className="grid gap-4 lg:grid-cols-2">
      <ChartCard title="Top 10 by available stock" description="Stock quantity on hand at the end of the range. This is not sales volume.">
        {!data.top_stock.available ? (
          <ChartNotice title="No stock on hand" reason={data.top_stock.reason} />
        ) : (
          <BarList unit={unit} rows={data.top_stock.rows.map((r) => ({ key: r.product, label: r.product, value: r.quantity }))} />
        )}
      </ChartCard>
      <ChartCard title="Top 10 fastest moving" description="Stock units dispatched in the range, from recorded ledger dispatches. Not order or sales volume.">
        {!data.fastest_moving.available ? (
          <ChartNotice
            config={/not recorded in the IMS/.test(data.fastest_moving.reason ?? "")}
            title={/not recorded in the IMS/.test(data.fastest_moving.reason ?? "") ? "Dispatches are not recorded yet" : "No dispatches recorded"}
            reason={data.fastest_moving.reason}
          />
        ) : data.fastest_moving.rows.length === 0 ? (
          <p className="text-muted-foreground py-6 text-center text-sm">No dispatches were recorded in this range.</p>
        ) : (
          <BarList unit={unit} rows={data.fastest_moving.rows.map((r) => ({ key: r.product, label: r.product, value: r.quantity }))} />
        )}
      </ChartCard>
    </div>
  )
}

function MetricTile({ label, hint, metric, unit }: { label: string; hint: string; metric: Metric; unit: string }) {
  return (
    <div role="group" aria-label={label} className="rounded-lg border p-3">
      <p className="text-muted-foreground text-xs font-medium">{label}</p>
      {metric.value === null ? (
        <>
          <p className="text-muted-foreground mt-1 text-base font-medium">Not recorded</p>
          <p className="text-muted-foreground mt-1 text-xs">{metric.reason}</p>
        </>
      ) : (
        <>
          <p className="mt-1 text-2xl font-semibold">
            {fmt(metric.value)} <span className="text-muted-foreground text-sm font-normal">{unit}</span>
          </p>
          <p className="text-muted-foreground mt-1 text-xs">{hint}{metric.note ? ` ${metric.note}` : ""}</p>
        </>
      )}
    </div>
  )
}

export function RtoAnalytics({ data, unit }: { data: ImsAnalytics; unit: string }) {
  const r = data.rto
  return (
    <ChartCard
      title="RTO analytics"
      description="Shipment counts come from stored Shiprocket and NimbusPost scans. Quantities come from staff-confirmed warehouse 402 return receipts."
      actions={<Link href="/ims/shipment-stock" className="text-primary text-xs underline-offset-2 hover:underline">Shipment Stock</Link>}
    >
      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
        <MetricTile label="RTO initiated" hint="Shipments whose first RTO scan is in the range." metric={r.initiated} unit="shipments" />
        <MetricTile label="RTO delivered" hint="Shipments first reported RTO delivered in the range." metric={r.delivered} unit="shipments" />
        <MetricTile label="Awaiting verification (OMS)" hint="OMS RTO records." metric={r.awaiting_oms} unit="records" />
        <MetricTile label="Awaiting verification (IMS 402)" hint="Deducted parcels not yet counted." metric={r.awaiting_ims} unit="shipments" />
        <MetricTile label="Sellable restored to 402" hint="Confirmed in the range." metric={r.sellable_restored} unit={unit} />
        <MetricTile label="Damaged received" hint="Recorded, not restored." metric={r.damaged_received} unit={unit} />
      </div>
    </ChartCard>
  )
}

export function AdjustmentAnalytics({ data, unit }: { data: ImsAnalytics; unit: string }) {
  const { adjustments } = data
  const max = Math.max(1, ...adjustments.rows.flatMap((r) => [r.added ?? 0, r.removed ?? 0]))
  const bar = (value: number | null, color: string, label: string) => (
    <div className="flex items-center gap-2" title={`${label}: ${show(value)} ${value === null ? "" : unit}`}>
      <span className="text-muted-foreground w-16 shrink-0 text-xs">{label}</span>
      <div className="bg-muted h-2 flex-1 overflow-hidden rounded-sm" aria-hidden>
        {value !== null && <div className="h-full rounded-r-sm" style={{ width: `${(value / max) * 100}%`, background: color }} />}
      </div>
      <span className="w-20 shrink-0 text-right text-xs tabular-nums">{show(value)}</span>
    </div>
  )
  return (
    <ChartCard title="Stock adjustment analytics" description={`Manual entries, stock-count corrections, discrepancies and automated shipment movements in the range${unit ? `, in ${unit}` : ""}.`}>
      {!adjustments.available ? (
        <ChartNotice title="No movements recorded" reason={adjustments.reason} />
      ) : (
        <ul className="grid gap-4 md:grid-cols-2">
          {adjustments.rows.map((row) => (
            <li key={row.key} aria-label={row.label} className="space-y-2 rounded-lg border p-3">
              <div className="flex items-baseline justify-between gap-2">
                <span className="text-sm font-medium">{row.label}</span>
                <span className="text-muted-foreground text-xs">{row.entries === null ? "Not recorded" : `${fmt(row.entries)} ledger entries`}</span>
              </div>
              {row.reason ? (
                <p className="text-muted-foreground text-xs">{row.reason}</p>
              ) : (
                <>
                  {bar(row.added, "var(--viz-inward)", "Added")}
                  {bar(row.removed, "var(--viz-outward)", "Removed")}
                </>
              )}
            </li>
          ))}
        </ul>
      )}
    </ChartCard>
  )
}
