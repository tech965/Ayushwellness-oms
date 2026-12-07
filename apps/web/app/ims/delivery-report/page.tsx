"use client"

import * as React from "react"
import Link from "next/link"
import { ChevronDown, ChevronRight, Download, Package, PackageCheck, RefreshCw, Undo2 } from "lucide-react"
import { toast } from "sonner"

import { fmt } from "@/components/ims/common"
import { PageHeader } from "@/components/shared/page-header"
import { QueryStates } from "@/components/shared/query-states"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { getApiErrorMessage } from "@/lib/api-client"
import { istDateKey } from "@/lib/ist-date"
import { downloadProductReport, useDeliveredProducts, type DeliveredRange, type ReportKind } from "@/services/ims-delivered-products"
import type { ConvertedSku, DeliveredProductsReport, SkuPacks, UnitQuantity } from "@/types/ims-delivered-products"

import { MonthlyCohortReport } from "./cohort"

type Preset = "today" | "this_month" | "last_month"

const PRESETS: { value: Preset; label: string }[] = [
  { value: "today", label: "Today" },
  { value: "this_month", label: "This month" },
  { value: "last_month", label: "Last month" },
]

/** IST calendar dates, whatever the browser's time zone. */
function presetRange(preset: Preset, today: string): DeliveredRange {
  if (preset === "today") return { date_from: today, date_to: today }
  const [y, m] = today.split("-").map(Number)
  const back = preset === "last_month" ? 1 : 0
  const iso = (d: Date) => d.toISOString().slice(0, 10)
  return {
    date_from: iso(new Date(Date.UTC(y, m - 1 - back, 1))),
    date_to: back ? iso(new Date(Date.UTC(y, m - 1, 0))) : today,
  }
}

const count = (n: number, word: string) => `${fmt(n)} ${word}${n === 1 ? "" : "s"}`
/** Each counting unit on its own; units are never added together. */
const unitText = (units: UnitQuantity[]) => units.map((u) => `${fmt(u.quantity)} ${u.unit}`).join(" · ")

function SummaryCard({
  title,
  units,
  lines,
  open,
  onToggle,
  icon: Icon,
  tone,
}: {
  title: string
  units: UnitQuantity[]
  lines: string[]
  open: boolean
  onToggle: () => void
  icon: typeof PackageCheck
  tone: string
}) {
  return (
    <button
      type="button"
      onClick={onToggle}
      aria-expanded={open}
      className={`bg-card hover:border-primary/50 focus-visible:ring-ring flex w-full items-start justify-between gap-4 rounded-xl border p-5 text-left shadow-sm transition-colors outline-none focus-visible:ring-2 ${open ? "border-primary" : ""}`}
    >
      <span className="min-w-0 space-y-1">
        <span className="text-muted-foreground block text-sm font-medium">{title}</span>
        {units.length ? (
          units.map((u) => (
            <span key={u.unit} className="block text-3xl font-semibold tabular-nums">
              {fmt(u.quantity)} <span className="text-muted-foreground text-base font-medium">{u.unit}</span>
            </span>
          ))
        ) : (
          <span className="block text-4xl font-semibold tabular-nums">0</span>
        )}
        {lines.map((line) => (
          <span key={line} className="text-muted-foreground block text-xs">{line}</span>
        ))}
        <span className="text-primary flex items-center gap-1 pt-1 text-xs font-medium">
          {open ? <ChevronDown className="size-3.5" /> : <ChevronRight className="size-3.5" />}
          {open ? "Hide product breakdown" : "Show product breakdown"}
        </span>
      </span>
      <span className={`flex size-11 shrink-0 items-center justify-center rounded-lg ${tone}`}>
        <Icon className="size-5" />
      </span>
    </button>
  )
}

/** A category, laid out like the IMS Categories page. */
function CategorySection({ name, products, summary, children }: { name: string; products: number; summary: string; children: React.ReactNode }) {
  const [open, setOpen] = React.useState(true)
  return (
    <section className="bg-card overflow-hidden rounded-lg border" aria-label={name}>
      <button
        type="button"
        className="hover:bg-muted/40 flex w-full flex-wrap items-center justify-between gap-3 px-4 py-3 text-left"
        onClick={() => setOpen((o) => !o)}
        aria-expanded={open}
      >
        <span className="flex items-center gap-2 font-semibold">
          {open ? <ChevronDown className="size-4" /> : <ChevronRight className="size-4" />}
          {name}
        </span>
        <span className="text-muted-foreground flex items-center gap-5 text-sm">
          <span><span className="tabular-nums">{fmt(products)}</span> products</span>
          <span className="text-foreground font-semibold tabular-nums">{summary}</span>
        </span>
      </button>
      {open && children}
    </section>
  )
}

function ProductName({ name, unverified, label }: { name: string; unverified: boolean; label: string }) {
  return (
    <span className="flex min-w-0 flex-wrap items-center gap-2">
      <span className="bg-muted text-muted-foreground flex size-9 shrink-0 items-center justify-center rounded-md border">
        <Package className="size-4" />
      </span>
      <span className="font-medium">{name}</span>
      {unverified && (
        <Badge variant="outline" className="border-amber-500/50 text-[0.65rem] text-amber-700 dark:text-amber-400">{label}</Badge>
      )}
    </span>
  )
}

function PackList({ packs }: { packs: SkuPacks[] }) {
  return (
    <ul className="text-muted-foreground min-w-48 space-y-0.5 text-xs whitespace-normal">
      {packs.map((p) => (
        <li key={p.sku}>
          <span className="font-mono">{p.sku}</span>
          {p.label ? ` (${p.label})` : ""}: <strong className="text-foreground tabular-nums">{fmt(p.quantity)}</strong> packs
        </li>
      ))}
    </ul>
  )
}

/** How each product's units were made from the packs ordered. */
function ConvertedList({ skus }: { skus: ConvertedSku[] }) {
  return (
    <ul className="text-muted-foreground min-w-48 space-y-0.5 text-xs whitespace-normal">
      {skus.map((s) => (
        <li key={`${s.sku}-${s.unit}-${s.per_pack}-${s.basis}`}>
          <span className="font-mono">{s.sku}</span>: {count(s.quantity, "pack")} × {fmt(s.per_pack)} ={" "}
          <strong className="text-foreground tabular-nums">{fmt(s.units)}</strong> {s.unit}
        </li>
      ))}
    </ul>
  )
}

function sumUnits(units: UnitQuantity[]) {
  const found = new Map<string, number>()
  for (const u of units) found.set(u.unit, (found.get(u.unit) ?? 0) + u.quantity)
  return [...found].map(([unit, quantity]) => ({ unit, quantity }))
}

type Delivered = DeliveredProductsReport["delivered"]

function DeliveredBreakdown({ data }: { data: Delivered }) {
  return (
    <div className="space-y-3">
      {data.categories.map((c) => (
        <CategorySection key={c.category} name={c.category} products={c.products.length} summary={unitText(c.units)}>
          <ul>
            {c.products.map((p) => {
              const sold = p.skus.filter((s) => s.packs)
              return (
                <li key={p.name} className="flex flex-wrap items-center justify-between gap-3 border-t px-4 py-2.5 text-sm">
                  <ProductName name={p.name} unverified={false} label="" />
                  <span className="space-y-0.5 text-right">
                    <span className="block font-semibold tabular-nums">{fmt(p.quantity)} {p.unit}</span>
                    {sold.length > 0 && (
                      <ul className="text-muted-foreground min-w-48 space-y-0.5 text-xs whitespace-normal">
                        {sold.map((s) => (
                          <li key={s.sku}>
                            <span className="font-mono">{s.sku}</span>: {count(s.packs, "pack")} × {fmt(s.units_per_pack)} ={" "}
                            <strong className="text-foreground tabular-nums">{fmt(s.units)}</strong> {p.unit}
                          </li>
                        ))}
                      </ul>
                    )}
                  </span>
                </li>
              )
            })}
          </ul>
          <div className="bg-muted/30 flex items-center justify-between border-t px-4 py-2 text-sm font-semibold">
            <span>{c.category} total</span>
            <span className="tabular-nums">{unitText(c.units)}</span>
          </div>
        </CategorySection>
      ))}
    </div>
  )
}

/** Delivered per Shopify, but not counted: unmapped items and unclear deliveries. */
const RTO_COLUMNS = [
  { key: "sellable", label: "Sellable" },
  { key: "damaged", label: "Damaged / unusable" },
  { key: "missing", label: "Missing" },
  { key: "awaiting", label: "Awaiting receipt" },
  { key: "unreconciled", label: "Received or missing, stock not reconciled" },
] as const

function RtoBreakdown({ data }: { data: DeliveredProductsReport }) {
  const s = data.rto.shipments
  return (
    <div className="space-y-3">
      <dl className="grid gap-3 sm:grid-cols-4" aria-label="RTO parcel status">
        {[
          ["RTO Initiated", s.initiated],
          ["RTO In Transit", s.in_transit],
          ["RTO Delivered, awaiting receipt", s.awaiting_receipt],
          ["Physically received", s.received],
        ].map(([label, n]) => (
          <div key={label} className="bg-card rounded-lg border p-3">
            <dt className="text-muted-foreground text-xs">{label}</dt>
            <dd className="text-xl font-semibold tabular-nums">{fmt(Number(n))}</dd>
            <dd className="text-muted-foreground text-[0.65rem]">parcels</dd>
          </div>
        ))}
      </dl>
      {data.rto.categories.map((c) => {
        const received = sumUnits(c.products.flatMap((p) => p.units.map((u) => ({ unit: u.unit, quantity: u.sellable + u.damaged }))))
          .filter((u) => u.quantity)
        return (
          <CategorySection key={c.category} name={c.category} products={c.products.length} summary={received.length ? `${unitText(received)} received` : "0 received"}>
            <div className="overflow-x-auto border-t">
              <Table aria-label={`${c.category} returns`}>
                <TableHeader>
                  <TableRow>
                    <TableHead>Product</TableHead>
                    <TableHead>Unit</TableHead>
                    {RTO_COLUMNS.map((col) => (
                      <TableHead key={col.key} className="text-right leading-tight whitespace-normal">{col.label}</TableHead>
                    ))}
                    <TableHead className="leading-tight whitespace-normal">Awaiting receipt by SKU</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {c.products.map((p) => {
                    const rows = p.units.length
                      ? p.units
                      : [{ unit: p.approved_unit ?? "Not approved", sellable: 0, damaged: 0, missing: 0, awaiting: 0, unreconciled: 0 }]
                    return rows.map((u, n) => (
                      <TableRow key={`${p.key}-${u.unit}`}>
                        <TableCell className="whitespace-normal">
                          {n === 0 && <ProductName name={p.name} unverified={p.has_unverified} label="unverified returns" />}
                        </TableCell>
                        <TableCell className="text-muted-foreground text-xs">{u.unit}</TableCell>
                        {RTO_COLUMNS.map((col) => (
                          <TableCell key={col.key} className="text-right tabular-nums">{fmt(u[col.key])}</TableCell>
                        ))}
                        <TableCell>
                          {n === 0 && (p.awaiting_converted.length || p.awaiting_packs.length) ? (
                            <>
                              {p.awaiting_converted.length > 0 && <ConvertedList skus={p.awaiting_converted} />}
                              {p.awaiting_packs.length > 0 && (
                                <>
                                  <span className="block text-xs text-amber-700 dark:text-amber-400">Unit not approved:</span>
                                  <PackList packs={p.awaiting_packs} />
                                </>
                              )}
                            </>
                          ) : "—"}
                        </TableCell>
                      </TableRow>
                    ))
                  })}
                </TableBody>
              </Table>
            </div>
          </CategorySection>
        )
      })}
    </div>
  )
}

function Orders({ title, shown, total, head, rows }: {
  title: string
  shown: number
  total: number
  head: string[]
  rows: { key: string; cells: React.ReactNode[] }[]
}) {
  const [open, setOpen] = React.useState(false)
  if (!total) return null
  return (
    <section className="space-y-2">
      <Button variant="outline" size="sm" aria-expanded={open} onClick={() => setOpen((o) => !o)}>
        {open ? <ChevronDown className="size-3.5" /> : <ChevronRight className="size-3.5" />} {title} ({fmt(total)})
      </Button>
      {open && (
        <>
          <p className="text-muted-foreground text-xs" role="note">
            Showing {fmt(shown)} of {fmt(total)}. The Excel download lists all of them.
          </p>
          <div className="bg-card max-h-96 overflow-auto rounded-md border">
            <Table aria-label={title}>
              <TableHeader>
                <TableRow>
                  {head.map((h) => (
                    <TableHead key={h}>{h}</TableHead>
                  ))}
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.map((r) => (
                  <TableRow key={r.key}>
                    {r.cells.map((cell, n) => (
                      <TableCell key={n} className="text-xs whitespace-normal">{cell}</TableCell>
                    ))}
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

function Reload({ onReload, loading }: { onReload: () => void; loading: boolean }) {
  return (
    <Button variant="ghost" size="sm" className="h-7 px-2 text-xs" onClick={onReload} disabled={loading} title="Re-reads the stored data. Shopify and Shiprocket are refreshed by the fetch scripts.">
      <RefreshCw className={`size-3.5 ${loading ? "animate-spin" : ""}`} /> Reload report
    </Button>
  )
}

const SKU_STATUS = {
  inactive: "Deactivated: not in totals",
  registered_no_conversion: "Registered, no unit conversion",
  unregistered: "Not registered",
} as const

/** SKUs whose packs are not in the product totals above, so nothing delivered
 * disappears: deactivated ones, and ones with no unit conversion or no registration. */
function OtherSkus({ data }: { data: DeliveredProductsReport }) {
  const rows = [
    ...(data.delivered.other_skus ?? []).map((o) => ({ key: `d-${o.sku}`, sku: o.sku, name: o.name, packs: o.quantity, where: "Delivered", status: SKU_STATUS[o.status] })),
    ...(data.inactive_skus ?? []).map((o) => ({ key: `i-${o.sku}`, sku: o.sku, name: "", packs: o.packs, where: "RTO / awaiting return", status: SKU_STATUS.inactive })),
    ...data.unknown_skus.filter((u) => u.rto_quantity > 0).map((u) => ({
      key: `u-${u.sku}`, sku: u.sku, name: u.name ?? "", packs: u.rto_quantity, where: "RTO / awaiting return",
      status: u.registered ? SKU_STATUS.registered_no_conversion : SKU_STATUS.unregistered,
    })),
  ]
  if (!rows.length) return null
  return (
    <section aria-label="Other SKUs" className="space-y-2">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h2 className="text-sm font-semibold">Other SKUs (packs, not converted)</h2>
        <Link href="/ims/skus" className="text-primary text-xs underline-offset-2 hover:underline">Manage SKUs</Link>
      </div>
      <div className="bg-card max-h-72 overflow-auto rounded-md border">
        <Table aria-label="Other SKUs">
          <TableHeader>
            <TableRow>
              <TableHead>SKU</TableHead>
              <TableHead>Product</TableHead>
              <TableHead>In</TableHead>
              <TableHead className="text-right">Packs</TableHead>
              <TableHead>Status</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {rows.map((r) => (
              <TableRow key={r.key}>
                <TableCell className="font-mono text-xs">{r.sku}</TableCell>
                <TableCell className="text-xs whitespace-normal">{r.name || "—"}</TableCell>
                <TableCell className="text-xs">{r.where}</TableCell>
                <TableCell className="text-right tabular-nums">{fmt(r.packs)}</TableCell>
                <TableCell className="text-xs">{r.status}</TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </div>
    </section>
  )
}

function DateRangeReport({ switcher }: { switcher: React.ReactNode }) {
  const [today] = React.useState(() => istDateKey(new Date()))
  const [range, setRange] = React.useState<DeliveredRange>(() => presetRange("this_month", today))
  const [view, setView] = React.useState<ReportKind | null>(null)
  const [downloading, setDownloading] = React.useState<ReportKind | null>(null)
  const invalid = !range.date_from || !range.date_to || range.date_from > range.date_to
  const query = useDeliveredProducts(range, !invalid)
  const toggle = (kind: ReportKind) => setView((v) => (v === kind ? null : kind))

  async function download(kind: ReportKind) {
    setDownloading(kind)
    try {
      await downloadProductReport(kind, range)
    } catch (e) {
      toast.error(getApiErrorMessage(e))
    } finally {
      setDownloading(null)
    }
  }

  return (
    <div className="space-y-5">
      <PageHeader
        title="Delivered & RTO Products"
        description="Delivered products from Shopify fulfilments, and returned products from Shiprocket tracking and staff receipts, by IMS category. Dates are IST."
        actions={
          <>
            {(["delivered", "rto"] as const).map((kind) => (
              <Button key={kind} variant={kind === "rto" ? "outline" : "default"} onClick={() => download(kind)} disabled={invalid || downloading !== null}>
                <Download className="size-4" /> {downloading === kind ? "Preparing…" : kind === "rto" ? "RTO Excel" : "Delivered Excel"}
              </Button>
            ))}
          </>
        }
      />
      {switcher}

      <div className="bg-card flex flex-wrap items-end gap-3 rounded-md border p-3">
        {PRESETS.map((p) => {
          const preset = presetRange(p.value, today)
          const active = preset.date_from === range.date_from && preset.date_to === range.date_to
          return (
            <Button key={p.value} variant={active ? "default" : "outline"} aria-pressed={active} onClick={() => setRange(preset)}>
              {p.label}
            </Button>
          )
        })}
        {(["date_from", "date_to"] as const).map((key) => (
          <div key={key} className="space-y-1">
            <Label htmlFor={`dp-${key}`}>{key === "date_from" ? "From date" : "To date"}</Label>
            <Input id={`dp-${key}`} type="date" className="w-40" value={range[key]} onChange={(e) => setRange((r) => ({ ...r, [key]: e.target.value }))} />
          </div>
        ))}
      </div>

      {invalid ? (
        <p role="alert" className="text-sm text-red-600">Choose a From date that is not after the To date.</p>
      ) : (
        <QueryStates isLoading={query.isLoading} isError={query.isError} error={query.error} data={query.data} onRetry={() => query.refetch()}>
          {(data) => {
            const d = data.delivered
            const r = data.rto
            const awaiting = r.units.filter((u) => u.awaiting).map((u) => ({ unit: u.unit, quantity: u.awaiting }))
            return (
              <div className="space-y-4">
                <div className="grid gap-4 md:grid-cols-2">
                  <SummaryCard
                    title="Total Delivered Products"
                    units={d.units}
                    open={view === "delivered"}
                    onToggle={() => toggle("delivered")}
                    icon={PackageCheck}
                    tone="bg-primary/10 text-primary"
                    lines={[
                      `From ${count(d.orders.delivered, "delivered order")} with a Delivered status in Shopify`,
                    ]}
                  />
                  <SummaryCard
                    title="Total RTO Products"
                    units={r.units.filter((u) => u.received).map((u) => ({ unit: u.unit, quantity: u.received }))}
                    open={view === "rto"}
                    onToggle={() => toggle("rto")}
                    icon={Undo2}
                    tone="bg-orange-500/10 text-orange-600 dark:text-orange-400"
                    lines={[
                      "Physically received and confirmed by staff (sellable + damaged)",
                      ...(awaiting.length ? [`Awaiting receipt, not received: ${unitText(awaiting)}`] : []),
                      ...(r.awaiting_packs ? [`Plus ${fmt(r.awaiting_packs)} awaiting SKU packs with no approved counting unit`] : []),
                      ...(r.shipments.received_unreconciled
                        ? [`${count(r.shipments.received_unreconciled, "received parcel")} awaiting stock reconciliation`]
                        : []),
                      `Parcels: ${fmt(r.shipments.initiated)} initiated · ${fmt(r.shipments.in_transit)} in transit · ${fmt(r.shipments.awaiting_receipt)} awaiting receipt · ${fmt(r.shipments.received)} received`,
                    ]}
                  />
                </div>
                <Reload onReload={() => query.refetch()} loading={query.isFetching ?? false} />

                <OtherSkus data={data} />
                {view === "delivered" && (
                  <div className="space-y-3">
                    <DeliveredBreakdown data={d} />
                  </div>
                )}
                {view === "rto" && (
                  <div className="space-y-3">
                    <RtoBreakdown data={data} />
                    <Orders
                      title="RTO orders"
                      shown={r.orders.length}
                      total={r.orders_total}
                      head={["RTO status", "Date", "Order ID", "AWB", "Items (SKU × quantity)", "Staff receipt", "Stock"]}
                      rows={r.orders.map((o, n) => ({
                        key: `${o.awb}-${n}`,
                        cells: [
                          o.status, o.date ?? "—", o.order_number ?? "—", o.awb ?? "—", o.items || o.note || "—",
                          o.sellable === null ? "—" : `${fmt(o.sellable)} sellable · ${fmt(o.damaged ?? 0)} damaged · ${fmt(o.missing ?? 0)} missing`,
                          o.stock ?? "—",
                        ],
                      }))}
                    />
                  </div>
                )}
              </div>
            )
          }}
        </QueryStates>
      )}
    </div>
  )
}

type Mode = "range" | "cohort"

/** The report has two views: the date-range report (what was delivered / returned between two
 * dates) and the monthly order cohort (every order placed in a month and where it stands). */
export default function ImsDeliveredProductsPage() {
  // `?view=cohort` opens the cohort view directly. Read from the address bar without an effect;
  // the server renders the date-range view.
  const linked = React.useSyncExternalStore(
    (notify) => {
      window.addEventListener("popstate", notify)
      return () => window.removeEventListener("popstate", notify)
    },
    () => new URLSearchParams(window.location.search).get("view"),
    () => null
  )
  const [picked, setPicked] = React.useState<Mode | null>(null)
  const mode: Mode = picked ?? (linked === "cohort" ? "cohort" : "range")

  const choose = (next: Mode) => {
    setPicked(next)
    const url = new URL(window.location.href)
    if (next === "cohort") url.searchParams.set("view", "cohort")
    else url.searchParams.delete("view")
    window.history.replaceState(null, "", url)
  }

  const switcher = (
    <Tabs value={mode} onValueChange={(v) => choose(v as Mode)}>
      <TabsList aria-label="Report view">
        <TabsTrigger value="range">Date range</TabsTrigger>
        <TabsTrigger value="cohort">Monthly order cohort</TabsTrigger>
      </TabsList>
    </Tabs>
  )
  return mode === "cohort" ? <MonthlyCohortReport switcher={switcher} /> : <DateRangeReport switcher={switcher} />
}
