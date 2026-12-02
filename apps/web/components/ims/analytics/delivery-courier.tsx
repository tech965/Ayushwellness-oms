"use client"

import * as React from "react"
import { AlertTriangle, Ban, Info, PackageCheck, PackageSearch, Truck, Undo2, Unlink } from "lucide-react"
import { Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts"

import { fmt } from "@/components/ims/common"
import { StatTile } from "@/components/shared/stat-tile"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Badge } from "@/components/ui/badge"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import type { DeliveryReport } from "@/types/ims-delivery-report"

import { ChartCard, ChartTooltip, Legend, shortDate, useAnimate } from "./shared"

const axis = { tick: { fontSize: 11, fill: "var(--muted-foreground)" }, tickLine: false, axisLine: false } as const
const WRAP = "text-right leading-tight whitespace-normal"
const EVENT = { delivered: "Delivered", courier_rto: "Courier RTO Delivered" } as const

/** Whether the courier data behind the figures is there and complete. */
export function CoverageNotice({ data }: { data: DeliveryReport }) {
  const { coverage, tracking } = data.courier
  if (!coverage.fetched)
    return (
      <Alert className="border-amber-500/40 bg-amber-500/5">
        <AlertTriangle className="size-4" />
        <AlertTitle>No Shiprocket data has been fetched into this database</AlertTitle>
        <AlertDescription>
          Only deliveries already tracked in this OMS database can appear. Historical Shiprocket shipments are missing until
          they are fetched.
        </AlertDescription>
      </Alert>
    )
  const spans = coverage.spans.map((s) => `${s.from} to ${s.to}`).join("; ") || "none completely"
  return (
    <Alert className={coverage.covers_range ? undefined : "border-amber-500/40 bg-amber-500/5"}>
      {coverage.covers_range ? <Info className="size-4" /> : <AlertTriangle className="size-4" />}
      <AlertTitle>
        {coverage.covers_range ? "Shiprocket data covers these dates" : "Shiprocket data does not fully cover these dates"}
      </AlertTitle>
      <AlertDescription>
        <p>
          Fetched orders created {spans} ({fmt(coverage.orders)} orders, {fmt(coverage.pages)} pages).
          {!coverage.covers_range &&
            ` For complete figures, orders created from ${coverage.needed_from} to the To date are needed, so parcels may be missing.`}
        </p>
        {coverage.incomplete_windows > 0 && <p>{fmt(coverage.incomplete_windows)} month(s) were not fetched completely.</p>}
        {tracking.pending > 0 && (
          <p>
            Tracking history is not yet read for {fmt(tracking.pending)} parcel(s); their dates come from the Shiprocket order
            list.
          </p>
        )}
      </AlertDescription>
    </Alert>
  )
}

export function CourierTiles({ data }: { data: DeliveryReport }) {
  const { parcels, matched } = data.courier
  return (
    <section className="space-y-2">
      <h2 className="text-base font-semibold tracking-tight">Shipments reported by the courier</h2>
      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3" aria-label="Courier shipments">
        <StatTile label="Delivered parcels" value={fmt(parcels.delivered)} icon={PackageCheck} accent="blue" subtext={`${fmt(matched.delivered)} matched to an OMS order`} />
        <StatTile label="RTO Delivered parcels" value={fmt(parcels.rto_delivered)} icon={Undo2} accent="orange" subtext={`${fmt(matched.rto_delivered)} matched to an OMS order`} />
        <StatTile label="RTO in progress" value={fmt(parcels.rto_in_progress)} icon={Truck} accent="violet" subtext="Initiated in these dates, not yet delivered back" />
        <StatTile label="Cancelled" value={fmt(parcels.cancelled)} icon={Ban} accent="slate" subtext="Ordered in these dates; not counted anywhere else" />
        <StatTile label="Unmatched AWBs" value={fmt(matched.unmatched_awbs)} icon={Unlink} accent="amber" subtext="Delivered or RTO parcels with no OMS order" />
        <StatTile label="SKUs missing a mapping" value={fmt(data.courier.skus_without_conversion)} icon={PackageSearch} accent="amber" subtext="No approved SKU conversion" />
      </div>
    </section>
  )
}

export function CourierDailyChart({ daily }: { daily: DeliveryReport["courier"]["daily"] }) {
  const animate = useAnimate()
  const rows = daily.map((d) => ({ ...d, tick: shortDate(d.date), label: `${shortDate(d.date)} ${d.date.slice(0, 4)}` }))
  const series = [
    { key: "delivered", name: "Delivered parcels", color: "var(--viz-inward)" },
    { key: "rto_delivered", name: "RTO Delivered parcels", color: "var(--viz-outward)" },
  ]
  return (
    <ChartCard
      title="Courier parcels per day"
      description="Parcels, not units, by the courier's IST date, whether or not their contents are verified."
      table={
        rows.length ? (
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Date</TableHead>
                {series.map((s) => (
                  <TableHead key={s.key} className="text-right">{s.name}</TableHead>
                ))}
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((r) => (
                <TableRow key={r.date}>
                  <TableCell>{r.label}</TableCell>
                  <TableCell className="text-right tabular-nums">{fmt(r.delivered)}</TableCell>
                  <TableCell className="text-right tabular-nums">{fmt(r.rto_delivered)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        ) : null
      }
    >
      {!rows.length ? (
        <p className="text-muted-foreground rounded-md border border-dashed px-4 py-10 text-center text-sm">
          No courier deliveries or returns in these dates.
        </p>
      ) : (
        <>
          <Legend items={series.map((s) => ({ label: s.name, color: s.color }))} />
          <div className="h-64 w-full">
            <ResponsiveContainer width="100%" height="100%">
              <BarChart data={rows} barGap={2} margin={{ top: 4, right: 4, left: -8, bottom: 0 }}>
                <CartesianGrid stroke="var(--viz-grid)" vertical={false} />
                <XAxis dataKey="tick" minTickGap={16} {...axis} />
                <YAxis allowDecimals={false} {...axis} />
                <Tooltip cursor={{ fill: "var(--muted)", opacity: 0.4 }} content={<ChartTooltip unit="parcels" />} labelFormatter={(_, p) => p?.[0]?.payload?.label} />
                {series.map((s) => (
                  <Bar key={s.key} dataKey={s.key} name={s.name} fill={s.color} radius={[4, 4, 0, 0]} maxBarSize={22} isAnimationActive={animate} />
                ))}
              </BarChart>
            </ResponsiveContainer>
          </div>
        </>
      )}
    </ChartCard>
  )
}

const PACK_COLUMNS = [
  { key: "delivered_packs", label: "Delivered" },
  { key: "verified_delivered_packs", label: "Delivered and verified" },
  { key: "rto_delivered_packs", label: "RTO Delivered (courier)" },
  { key: "rto_in_progress_packs", label: "RTO in progress" },
  { key: "cancelled_packs", label: "Cancelled" },
] as const

export function CourierSkuTable({ data }: { data: DeliveryReport }) {
  const { skus, parcels } = data.courier
  return (
    <section className="space-y-2">
      <div>
        <h2 className="text-base font-semibold tracking-tight">Shiprocket SKU packs</h2>
        <p className="text-muted-foreground text-xs">
          What Shiprocket&apos;s order lines say, in packs, including parcels not verified against OMS. These are not stock
          figures, and packs of different sizes are not added together.
          {parcels.split_orders_without_pack_counts > 0 &&
            ` ${fmt(parcels.split_orders_without_pack_counts)} parcel(s) of orders with several shipments are left out: their contents per AWB are not recorded.`}
        </p>
      </div>
      <div className="bg-card overflow-x-auto rounded-md border">
        <Table aria-label="Shiprocket SKU packs">
          <TableHeader>
            <TableRow>
              <TableHead>Product name</TableHead>
              <TableHead>SKU</TableHead>
              {PACK_COLUMNS.map((c) => (
                <TableHead key={c.key} className={WRAP}>{c.label}</TableHead>
              ))}
              <TableHead>Mapping</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {skus.length === 0 && (
              <TableRow>
                <TableCell colSpan={PACK_COLUMNS.length + 3} className="text-muted-foreground py-8 text-center">
                  No Shiprocket order lines are stored for these dates.
                </TableCell>
              </TableRow>
            )}
            {skus.map((r) => (
              <TableRow key={r.sku}>
                <TableCell className="max-w-md whitespace-normal">{r.product}</TableCell>
                <TableCell className="font-mono text-xs">{r.sku}</TableCell>
                {PACK_COLUMNS.map((c) => (
                  <TableCell key={c.key} className="text-right tabular-nums">{fmt(r[c.key])}</TableCell>
                ))}
                <TableCell>
                  <Badge variant="outline" className={r.approved_conversion ? "text-[0.65rem]" : "border-amber-500/50 text-[0.65rem] text-amber-700 dark:text-amber-400"}>
                    {r.approved_conversion ? "approved" : "missing"}
                  </Badge>
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </div>
    </section>
  )
}

export function Exceptions({ data }: { data: DeliveryReport }) {
  return (
    <section className="space-y-3">
      <div>
        <h2 className="text-base font-semibold tracking-tight">Exceptions</h2>
        <p className="text-muted-foreground text-xs">
          Parcels whose contents could not be verified. No quantity is counted for them in the product or SKU figures.
        </p>
      </div>
      <div className="bg-card overflow-x-auto rounded-md border">
        <Table aria-label="Exception summary">
          <TableHeader>
            <TableRow>
              <TableHead>Event</TableHead>
              <TableHead>Reason</TableHead>
              <TableHead className="text-right">Parcels</TableHead>
              <TableHead className="text-right">Shiprocket packs</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {data.incomplete.length === 0 && (
              <TableRow>
                <TableCell colSpan={4} className="text-muted-foreground py-8 text-center">No exceptions in these dates.</TableCell>
              </TableRow>
            )}
            {data.incomplete.map((i) => (
              <TableRow key={`${i.event}-${i.code}`}>
                <TableCell className="whitespace-nowrap">{EVENT[i.event]}</TableCell>
                <TableCell className="whitespace-normal">{i.label}</TableCell>
                <TableCell className="text-right tabular-nums">{fmt(i.shipments)}</TableCell>
                <TableCell className="text-right tabular-nums">{fmt(i.packs)}</TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </div>
      {data.exceptions.length > 0 && (
        <>
          <p className="text-muted-foreground text-xs" role="note">
            Showing {fmt(data.exceptions.length)} of {fmt(data.exceptions_total)} parcels. The Excel download lists all of them.
          </p>
          <div className="bg-card max-h-96 overflow-auto rounded-md border">
            <Table aria-label="Exception parcels">
              <TableHeader>
                <TableRow>
                  <TableHead>Date</TableHead>
                  <TableHead>AWB</TableHead>
                  <TableHead>Order ID</TableHead>
                  <TableHead>Reason</TableHead>
                  <TableHead>Shiprocket order lines (SKU × packs)</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {data.exceptions.map((e, n) => (
                  <TableRow key={`${e.event}-${e.awb}-${n}`}>
                    <TableCell className="whitespace-nowrap">{e.date}</TableCell>
                    <TableCell className="font-mono text-xs">{e.awb ?? "—"}</TableCell>
                    <TableCell className="font-mono text-xs">{e.order_number ?? "—"}</TableCell>
                    <TableCell className="whitespace-normal">{e.label}</TableCell>
                    <TableCell className="font-mono text-xs whitespace-normal">{e.contents || "—"}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        </>
      )}
    </section>
  )
}
