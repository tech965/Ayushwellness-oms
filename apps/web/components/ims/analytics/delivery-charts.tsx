"use client"

import * as React from "react"
import { Bar, BarChart, CartesianGrid, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts"

import { fmt } from "@/components/ims/common"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import type { DeliveryReport } from "@/types/ims-delivery-report"

import { BarList, ChartCard, ChartTooltip, Legend, shortDate, useAnimate } from "./shared"

const TOP = 10
const DELIVERED = { name: "Delivered", color: "var(--viz-inward)" }
const RTO = { name: "RTO received", color: "var(--viz-outward)" }
const LEGEND = [DELIVERED, RTO].map((s) => ({ label: s.name, color: s.color }))
const axis = { tick: { fontSize: 11, fill: "var(--muted-foreground)" }, tickLine: false, axisLine: false } as const

const NONE = "Nothing recorded for this unit in the selected dates."

function Empty({ text = NONE }: { text?: string }) {
  return <p className="text-muted-foreground rounded-md border border-dashed px-4 py-10 text-center text-sm">{text}</p>
}

function PairTable({ head, rows }: { head: string; rows: { key: string; label: string; delivered: number; rto: number }[] }) {
  return (
    <Table>
      <TableHeader>
        <TableRow>
          <TableHead>{head}</TableHead>
          <TableHead className="text-right">Delivered</TableHead>
          <TableHead className="text-right">RTO received</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {rows.map((r) => (
          <TableRow key={r.key}>
            <TableCell>{r.label}</TableCell>
            <TableCell className="text-right tabular-nums">{fmt(r.delivered)}</TableCell>
            <TableCell className="text-right tabular-nums">{fmt(r.rto)}</TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  )
}

/** One product, or one SKU, in the charts. */
export interface ChartItem {
  key: string
  label: string
  /** Second, muted part of the label: SKU codes or the product name. */
  detail: string
  delivered: number
  rto_received: number
}

type Noun = "product" | "SKU"

const shorten = (text: string, max: number) => (text.length > max ? `${text.slice(0, max - 1)}…` : text)

/** Delivered beside RTO received for the entries with the most movement. */
export function ComparisonChart({ items, unit, noun }: { items: ChartItem[]; unit: string; noun: Noun }) {
  const animate = useAnimate()
  const moved = items
    .filter((r) => r.delivered || r.rto_received)
    .sort((a, b) => b.delivered + b.rto_received - (a.delivered + a.rto_received))
  const data = moved.slice(0, TOP).map((r) => ({ key: r.key, label: r.label, delivered: r.delivered, rto: r.rto_received }))
  const labels = new Map(data.map((d) => [d.key, d.label]))
  const head = noun === "SKU" ? "SKU" : "Product"
  return (
    <ChartCard
      title={`Delivered vs RTO by ${noun}`}
      description={
        moved.length > TOP
          ? `The ${TOP} ${noun}s with the most units, of ${moved.length}. The table lists every ${noun}.`
          : `Units per ${noun}.`
      }
      table={data.length ? <PairTable head={head} rows={data} /> : null}
    >
      {!data.length ? (
        <Empty />
      ) : (
        <>
          <Legend items={LEGEND} />
          <div style={{ height: Math.max(160, data.length * 46 + 40) }} className="w-full">
            <ResponsiveContainer width="100%" height="100%">
              <BarChart data={data} layout="vertical" barGap={2} margin={{ top: 4, right: 12, left: 4, bottom: 0 }}>
                <CartesianGrid stroke="var(--viz-grid)" horizontal={false} />
                <XAxis type="number" allowDecimals={false} {...axis} />
                {/* Keyed, not named: two entries may share a shortened name. */}
                <YAxis type="category" dataKey="key" width={noun === "SKU" ? 120 : 150} tickFormatter={(k) => shorten(labels.get(k) ?? "", noun === "SKU" ? 18 : 40)} {...axis} />
                <Tooltip cursor={{ fill: "var(--muted)", opacity: 0.4 }} content={<ChartTooltip unit={unit} />} labelFormatter={(_, p) => p?.[0]?.payload?.label} />
                <Bar dataKey="delivered" name={DELIVERED.name} fill={DELIVERED.color} radius={[0, 4, 4, 0]} maxBarSize={16} isAnimationActive={animate} />
                <Bar dataKey="rto" name={RTO.name} fill={RTO.color} radius={[0, 4, 4, 0]} maxBarSize={16} isAnimationActive={animate} />
              </BarChart>
            </ResponsiveContainer>
          </div>
        </>
      )}
    </ChartCard>
  )
}

/** Every day from the first to the last recorded one; days between are zero. */
export function dailySeries(daily: DeliveryReport["daily"], unit: string) {
  const mine = daily.filter((d) => d.unit === unit && (d.delivered || d.rto_received))
  if (!mine.length) return []
  const byDate = new Map(mine.map((d) => [d.date, d]))
  const out: { key: string; label: string; tick: string; delivered: number; rto: number }[] = []
  const last = mine[mine.length - 1].date
  const day = new Date(`${mine[0].date}T00:00:00Z`)
  let iso = mine[0].date
  while (iso <= last) {
    const found = byDate.get(iso)
    out.push({
      key: iso,
      label: `${shortDate(iso)} ${iso.slice(0, 4)}`,
      tick: shortDate(iso),
      delivered: found?.delivered ?? 0,
      rto: found?.rto_received ?? 0,
    })
    day.setUTCDate(day.getUTCDate() + 1)
    iso = day.toISOString().slice(0, 10)
  }
  return out
}

export function DailyTrendChart({ daily, unit }: { daily: DeliveryReport["daily"]; unit: string }) {
  const animate = useAnimate()
  const data = dailySeries(daily, unit)
  const dots = data.length <= 45
  return (
    <ChartCard
      title="Daily delivered and RTO trend"
      description="IST days. Delivered by the courier's delivery date; RTO by the date staff received the parcel."
      table={data.length ? <PairTable head="Date" rows={data} /> : null}
    >
      {!data.length ? (
        <Empty />
      ) : (
        <>
          <Legend items={LEGEND} />
          <div className="h-64 w-full">
            <ResponsiveContainer width="100%" height="100%">
              <LineChart data={data} margin={{ top: 8, right: 12, left: -8, bottom: 0 }}>
                <CartesianGrid stroke="var(--viz-grid)" vertical={false} />
                <XAxis dataKey="tick" minTickGap={24} {...axis} />
                <YAxis allowDecimals={false} {...axis} />
                <Tooltip content={<ChartTooltip unit={unit} />} labelFormatter={(_, p) => p?.[0]?.payload?.label} />
                <Line dataKey="delivered" name={DELIVERED.name} stroke={DELIVERED.color} strokeWidth={2} dot={dots ? { r: 3, fill: DELIVERED.color } : false} isAnimationActive={animate} />
                <Line dataKey="rto" name={RTO.name} stroke={RTO.color} strokeWidth={2} strokeDasharray="6 3" dot={dots ? { r: 3, fill: RTO.color } : false} isAnimationActive={animate} />
              </LineChart>
            </ResponsiveContainer>
          </div>
        </>
      )}
    </ChartCard>
  )
}

export function TopList({
  items,
  unit,
  noun,
  field,
}: {
  items: ChartItem[]
  unit: string
  noun: Noun
  field: "delivered" | "rto_received"
}) {
  const delivered = field === "delivered"
  const top = items.filter((r) => r[field] > 0).sort((a, b) => b[field] - a[field]).slice(0, 5)
  return (
    <ChartCard
      title={`${delivered ? "Top delivered" : "Highest RTO"} ${noun}s`}
      description={delivered ? "Units delivered to customers." : "Units physically received back (sellable and damaged)."}
    >
      {!top.length ? (
        <Empty text={delivered ? "No deliveries in these dates." : "No returns received in these dates."} />
      ) : (
        <BarList
          unit={unit}
          color={delivered ? DELIVERED.color : RTO.color}
          rows={top.map((r) => ({
            key: r.key,
            title: `${r.label} · ${r.detail}`,
            value: r[field],
            label: (
              <>
                <span className={noun === "SKU" ? "font-mono text-xs" : undefined}>{r.label}</span>
                <span className={`text-muted-foreground ml-2 ${noun === "SKU" ? "" : "font-mono text-xs"}`}>{r.detail}</span>
              </>
            ),
          }))}
        />
      )}
    </ChartCard>
  )
}
