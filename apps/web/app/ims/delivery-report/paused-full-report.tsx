"use client"

// PAUSED: the delivered + RTO report. No route renders this file (it is not a
// page.tsx). The page in use is ./page.tsx (Delivered Products).

import * as React from "react"
import { AlertTriangle, CheckCircle2, Download, Info, PackageCheck, PackageMinus, PackageX, Sigma, Undo2 } from "lucide-react"
import { toast } from "sonner"

import { ComparisonChart, DailyTrendChart, TopList, type ChartItem } from "@/components/ims/analytics/delivery-charts"
import { CourierDailyChart, CourierSkuTable, CourierTiles, CoverageNotice, Exceptions } from "@/components/ims/analytics/delivery-courier"
import { fmt, SimpleSelect, WarehouseBadge } from "@/components/ims/common"
import { PageHeader } from "@/components/shared/page-header"
import { QueryStates } from "@/components/shared/query-states"
import { StatTile } from "@/components/shared/stat-tile"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Table, TableBody, TableCell, TableFooter, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { getApiErrorMessage } from "@/lib/api-client"
import { downloadDeliveryReport, useDeliveryReport } from "@/services/ims-delivery-report"
import type { DeliveryPack, DeliveryQuantities, DeliveryReport } from "@/types/ims-delivery-report"

const IST_OFFSET_MS = 5.5 * 60 * 60 * 1000

/** Today's IST calendar date, whatever the browser's time zone. */
export function istToday(now = new Date()) {
  return new Date(now.getTime() + IST_OFFSET_MS).toISOString().slice(0, 10)
}

export function monthRange(today: string, monthsBack = 0) {
  const [y, m] = today.split("-").map(Number)
  const first = new Date(Date.UTC(y, m - 1 - monthsBack, 1))
  const last = new Date(Date.UTC(y, m - monthsBack, 0))
  const iso = (d: Date) => d.toISOString().slice(0, 10)
  return { date_from: iso(first), date_to: monthsBack ? iso(last) : today }
}

const COLUMNS: { key: keyof DeliveryQuantities; label: string }[] = [
  { key: "delivered", label: "Delivered" },
  { key: "delivered_no_deduction", label: "Of which no 402 deduction" },
  { key: "rto_sellable", label: "RTO sellable" },
  { key: "rto_damaged", label: "RTO damaged" },
  { key: "rto_missing", label: "RTO missing" },
  { key: "net_delivered", label: "Net delivered" },
  { key: "awaiting_receipt", label: "Awaiting (not counted)" },
]

function Tiles({ totals, unit, shipments }: { totals: DeliveryQuantities | undefined; unit: string; shipments: DeliveryReport["shipments"] }) {
  const value = (key: keyof DeliveryQuantities) => (totals ? fmt(totals[key]) : "0")
  const count = (n: number) => `${fmt(n)} shipment${n === 1 ? "" : "s"}`
  return (
    <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3" aria-label="Totals">
      <StatTile label="Verified delivered units" value={value("delivered")} icon={PackageCheck} accent="blue" subtext={`${unit} · ${count(shipments.delivered_counted)} · ${value("delivered_no_deduction")} with no 402 deduction`} />
      <StatTile label="Total RTO units" value={value("rto_received")} icon={Undo2} accent="orange" subtext={`${unit} physically received · ${count(shipments.rto_received)}`} />
      <StatTile label="Net delivered units" value={value("net_delivered")} icon={Sigma} accent="emerald" subtext={`${unit} · delivered − RTO physically received`} />
      <StatTile label="Damaged / unsellable returns" value={value("rto_damaged")} icon={PackageX} accent="amber" subtext={`${unit} received but not fit to sell`} />
      <StatTile label="Missing from returns" value={value("rto_missing")} icon={PackageMinus} accent="slate" subtext={`${unit} deducted but not received`} />
      <StatTile label="Awaiting physical receipt" value={value("awaiting_receipt")} icon={AlertTriangle} accent="violet" subtext={`${unit} · ${count(shipments.awaiting_receipt)} courier RTO Delivered, not counted`} />
    </div>
  )
}

function Completeness({ data }: { data: DeliveryReport }) {
  const w = data.warnings
  const notes = [
    w.delivered_undated && `${fmt(w.delivered_undated)} shipment(s) show Delivered with no courier scan, so they cannot be dated (any date).`,
    w.rto_delivered_undated && `${fmt(w.rto_delivered_undated)} shipment(s) show RTO Delivered with no courier scan (any date).`,
    w.delivered_dated_by_arrival && `${fmt(w.delivered_dated_by_arrival)} delivery(ies) had no readable courier time and are dated by when the update arrived.`,
    w.delivered_and_returned && `${fmt(w.delivered_and_returned)} delivered parcel(s) also have a return receipt. Check them.`,
    w.unattributed_returns && `${fmt(w.unattributed_returns)} return(s) cover several SKUs and cannot be split; they are shown against the SKUs together.`,
  ].filter(Boolean) as string[]
  const { delivered_incomplete: delivered, courier_rto_incomplete: rto } = data.shipments
  if (!data.incomplete.length && !notes.length) return null
  return (
    <Alert className="border-amber-500/40 bg-amber-500/5">
      <AlertTriangle className="size-4" />
      <AlertTitle>
        {delivered || rto
          ? `Incomplete: ${fmt(delivered)} delivered and ${fmt(rto)} courier RTO shipment(s) are not counted`
          : "Check these records"}
      </AlertTitle>
      <AlertDescription className="space-y-2">
        {data.incomplete.length > 0 && (
          <>
            <p>Their contents could not be verified, so no quantity is counted. See the Exceptions tab.</p>
            <ul className="list-disc space-y-0.5 pl-5" aria-label="Incomplete shipments">
              {data.incomplete.map((i) => (
                <li key={`${i.event}-${i.code}`}>
                  <strong className="tabular-nums">{fmt(i.shipments)}</strong> {i.event === "delivered" ? "delivered" : "courier RTO Delivered"}: {i.label}
                </li>
              ))}
            </ul>
          </>
        )}
        {notes.map((n) => (
          <p key={n}>{n}</p>
        ))}
      </AlertDescription>
    </Alert>
  )
}

// Headings wrap so every figure and the warehouse stay on screen.
const WRAP = "text-right leading-tight whitespace-normal"

function QuantityHeads() {
  return COLUMNS.map((c) => (
    <TableHead key={c.key} className={WRAP}>{c.label}</TableHead>
  ))
}

function QuantityCells({ row }: { row: DeliveryQuantities }) {
  return COLUMNS.map((c) => (
    <TableCell
      key={c.key}
      className={`text-right tabular-nums ${c.key === "net_delivered" ? "font-semibold" : ""} ${c.key === "awaiting_receipt" ? "text-muted-foreground" : ""}`}
    >
      {fmt(row[c.key])}
    </TableCell>
  ))
}

function Totals({ data, lead, trail }: { data: DeliveryReport; lead: number; trail: number }) {
  return (
    <TableFooter>
      {data.units.map((u) => (
        <TableRow key={u.unit}>
          <TableCell colSpan={lead} className="font-semibold">Total</TableCell>
          <TableCell>{u.unit}</TableCell>
          {COLUMNS.map((c) => (
            <TableCell key={c.key} className="text-right font-semibold tabular-nums">{fmt(u[c.key])}</TableCell>
          ))}
          <TableCell><WarehouseBadge code={data.warehouse.code} /></TableCell>
          <TableCell colSpan={trail} />
        </TableRow>
      ))}
    </TableFooter>
  )
}

function NoRows({ columns }: { columns: number }) {
  return (
    <TableRow>
      <TableCell colSpan={columns} className="text-muted-foreground py-8 text-center">
        No verified deliveries or returns for these dates.
      </TableCell>
    </TableRow>
  )
}

const plural = (n: number) => `${fmt(n)} pack${n === 1 ? "" : "s"}`

/** "AW-30: 2 packs × 1" for each SKU that has delivered or awaiting packs. */
function Packs({ packs }: { packs: DeliveryPack[] }) {
  const shown = packs.filter((p) => p.delivered_packs || p.awaiting_packs)
  if (!shown.length) return <span className="text-muted-foreground">—</span>
  return (
    <ul className="space-y-0.5 text-xs">
      {shown.map((p) => (
        <li key={p.sku} className="min-w-44 whitespace-normal">
          <span className="font-mono">{p.sku}</span>
          {": "}
          {plural(p.delivered_packs)}
          {p.units_per_pack.length === 1 ? ` × ${fmt(p.units_per_pack[0])}` : " (units per pack changed)"}
          {p.awaiting_packs ? <span className="text-muted-foreground"> · {plural(p.awaiting_packs)} awaiting</span> : null}
          {p.kit_component && <Badge variant="outline" className="ml-1.5 text-[0.65rem]">kit</Badge>}
        </li>
      ))}
    </ul>
  )
}

function NotSplit() {
  return (
    <Badge variant="outline" className="ml-2 font-sans text-[0.65rem]" title="A partial return covering these SKUs cannot be split between them">
      not split
    </Badge>
  )
}

function ProductTable({ data }: { data: DeliveryReport }) {
  return (
    <section className="space-y-2">
      <div>
        <h2 className="text-base font-semibold tracking-tight">Product summary</h2>
        <p className="text-muted-foreground text-xs">
          Every SKU grouped under the product it was deducted from, in that product&apos;s approved counting unit. Packs are
          shown per SKU and are not recorded for returns. A kit pack appears under each product it contains, so do not add pack counts together.
        </p>
      </div>
      <div className="bg-card overflow-x-auto rounded-md border">
        <Table aria-label="Product summary">
          <TableHeader>
            <TableRow>
              <TableHead>Product name</TableHead>
              <TableHead>Unit</TableHead>
              <QuantityHeads />
              <TableHead>Warehouse</TableHead>
              <TableHead className="leading-tight whitespace-normal">Delivered packs × units per pack</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {data.products.length === 0 && <NoRows columns={COLUMNS.length + 4} />}
            {data.products.map((p) => (
              <TableRow key={p.key}>
                <TableCell>
                  <div>
                    {p.product}
                    {p.unsplit_returns && <NotSplit />}
                  </div>
                  <div className="text-muted-foreground font-mono text-xs">{p.skus.join(", ")}</div>
                </TableCell>
                <TableCell className="text-muted-foreground">{p.unit}</TableCell>
                <QuantityCells row={p} />
                <TableCell><WarehouseBadge code={p.warehouse_code} /></TableCell>
                <TableCell><Packs packs={p.packs} /></TableCell>
              </TableRow>
            ))}
          </TableBody>
          {data.products.length > 0 && <Totals data={data} lead={1} trail={1} />}
        </Table>
      </div>
    </section>
  )
}

function SkuTable({ data }: { data: DeliveryReport }) {
  return (
    <section className="space-y-2">
      <div>
        <h2 className="text-base font-semibold tracking-tight">SKU breakdown</h2>
        <p className="text-muted-foreground text-xs">
          The SKUs behind each product, in the same counting unit. A kit SKU has one row per product it contains, each showing the same packs.
        </p>
      </div>
      <div className="bg-card overflow-x-auto rounded-md border">
        <Table aria-label="SKU breakdown">
          <TableHeader>
            <TableRow>
              <TableHead>Product name</TableHead>
              <TableHead>SKU</TableHead>
              <TableHead>Unit</TableHead>
              <QuantityHeads />
              <TableHead>Warehouse</TableHead>
              <TableHead className={WRAP}>Units per pack</TableHead>
              <TableHead className={WRAP}>Delivered packs</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {data.rows.length === 0 && <NoRows columns={COLUMNS.length + 6} />}
            {data.rows.map((r) => (
              <TableRow key={r.key}>
                <TableCell>{r.product}</TableCell>
                <TableCell className="font-mono text-xs">
                  {r.sku}
                  {!r.sku_attributed && <NotSplit />}
                  {r.kit_component && <Badge variant="outline" className="ml-2 font-sans text-[0.65rem]">kit</Badge>}
                </TableCell>
                <TableCell className="text-muted-foreground">{r.unit}</TableCell>
                <QuantityCells row={r} />
                <TableCell><WarehouseBadge code={r.warehouse_code} /></TableCell>
                <TableCell className="text-right tabular-nums">{r.units_per_pack.map((n) => fmt(n)).join(", ") || "—"}</TableCell>
                <TableCell className="text-right tabular-nums">{r.delivered_packs === null ? "—" : fmt(r.delivered_packs)}</TableCell>
              </TableRow>
            ))}
          </TableBody>
          {data.rows.length > 0 && <Totals data={data} lead={2} trail={2} />}
        </Table>
      </div>
    </section>
  )
}

function Charts({ items, unit, noun }: { items: ChartItem[]; unit: string; noun: "product" | "SKU" }) {
  return (
    <>
      <ComparisonChart items={items} unit={unit} noun={noun} />
      <div className="grid gap-5 lg:grid-cols-2">
        <TopList items={items} unit={unit} noun={noun} field="delivered" />
        <TopList items={items} unit={unit} noun={noun} field="rto_received" />
      </div>
    </>
  )
}

function Reconciliation({ data }: { data: DeliveryReport }) {
  const { rows, mismatches } = data.reconciliation
  if (!rows.length) return null
  return (
    <p className={`flex items-center gap-2 text-sm ${mismatches ? "text-red-600" : "text-muted-foreground"}`} role="status">
      {mismatches ? <AlertTriangle className="size-4" /> : <CheckCircle2 className="size-4 text-emerald-600" />}
      {mismatches
        ? `Warehouse 402 reconciliation: ${fmt(mismatches)} product(s) do not match the inventory ledger. See the reconciliation sheet in the Excel file.`
        : "Warehouse 402 reconciliation: the report matches the inventory ledger."}
    </p>
  )
}

export default function ImsDeliveryReportPage() {
  const [today] = React.useState(() => istToday())
  const [range, setRange] = React.useState(() => monthRange(today))
  const [unit, setUnit] = React.useState<string>()
  const [tab, setTab] = React.useState<string>()
  const [audit, setAudit] = React.useState(false)
  const [downloading, setDownloading] = React.useState(false)
  const invalid = !range.date_from || !range.date_to || range.date_from > range.date_to
  const query = useDeliveryReport(range, !invalid)

  async function download() {
    setDownloading(true)
    try {
      await downloadDeliveryReport(range, audit)
    } catch (e) {
      toast.error(getApiErrorMessage(e))
    } finally {
      setDownloading(false)
    }
  }

  return (
    <div className="space-y-5">
      <PageHeader
        title="Delivered & RTO Report"
        description="Customer deliveries and returns from Shiprocket and warehouse 402, by product and SKU. Dates are IST."
        actions={
          <Button onClick={download} disabled={invalid || downloading}>
            <Download className="size-4" /> {downloading ? "Preparing…" : "Download Excel"}
          </Button>
        }
      />

      <div className="bg-card flex flex-wrap items-end gap-3 rounded-md border p-3">
        {(["date_from", "date_to"] as const).map((key) => (
          <div key={key} className="space-y-1">
            <Label htmlFor={`dr-${key}`}>{key === "date_from" ? "From date" : "To date"}</Label>
            <Input
              id={`dr-${key}`}
              type="date"
              className="w-40"
              value={range[key]}
              onChange={(e) => setRange((r) => ({ ...r, [key]: e.target.value }))}
            />
          </div>
        ))}
        <Button variant="outline" onClick={() => setRange(monthRange(today))}>This month</Button>
        <Button variant="outline" onClick={() => setRange(monthRange(today, 1))}>Last month</Button>
        {(query.data?.units.length ?? 0) > 1 && (
          <div className="space-y-1">
            <Label>Counting unit (totals and charts)</Label>
            <SimpleSelect
              value={query.data!.units.some((u) => u.unit === unit) ? unit : query.data!.units[0].unit}
              onChange={setUnit}
              options={query.data!.units.map((u) => ({ label: u.unit, value: u.unit }))}
            />
          </div>
        )}
        <div className="ml-auto flex items-center gap-2 pb-2">
          <Checkbox id="dr-audit" checked={audit} onCheckedChange={(v) => setAudit(v === true)} />
          <Label htmlFor="dr-audit" className="text-sm font-normal">Add Order ID &amp; AWB audit sheet to Excel</Label>
        </div>
      </div>

      {invalid ? (
        <p role="alert" className="text-sm text-red-600">Choose a From date that is not after the To date.</p>
      ) : (
        <QueryStates isLoading={query.isLoading} isError={query.isError} error={query.error} data={query.data} onRetry={() => query.refetch()}>
          {(data) => {
            const selected = data.units.find((u) => u.unit === unit) ?? data.units[0]
            const label = selected?.unit ?? "units"
            const rows = data.rows.filter((r) => r.unit === selected?.unit)
            return (
              <div className="space-y-5">
                {!data.warehouse.available && (
                  <Alert variant="destructive">
                    <AlertTitle>Warehouse 402 is missing or inactive</AlertTitle>
                    <AlertDescription>No quantities can be reported.</AlertDescription>
                  </Alert>
                )}
                {!data.automation.active && (
                  <Alert>
                    <Info className="size-4" />
                    <AlertTitle>Warehouse 402 shipment automation is off</AlertTitle>
                    <AlertDescription>
                      Deliveries verified from Shiprocket and OMS are still counted, marked as having no 402 deduction. No stock is moved.
                    </AlertDescription>
                  </Alert>
                )}
                <CoverageNotice data={data} />
                <CourierTiles data={data} />
                <section className="space-y-2">
                  <h2 className="text-base font-semibold tracking-tight">Verified quantities</h2>
                  <Tiles totals={selected} unit={label} shipments={data.shipments} />
                </section>
                <Completeness data={data} />
                {/* With nothing verified yet, open on what the courier reports. */}
                <Tabs
                  value={tab ?? (data.products.length || !data.courier.skus.length ? "products" : "courier")}
                  onValueChange={setTab}
                  className="space-y-4"
                >
                  <TabsList className="h-auto flex-wrap">
                    <TabsTrigger value="products">Product summary</TabsTrigger>
                    <TabsTrigger value="skus">SKU breakdown</TabsTrigger>
                    <TabsTrigger value="courier">Shiprocket SKU packs</TabsTrigger>
                    <TabsTrigger value="exceptions">Exceptions ({fmt(data.exceptions_total)})</TabsTrigger>
                  </TabsList>
                  <TabsContent value="products" className="space-y-5">
                    <ProductTable data={data} />
                    <Charts
                      noun="product"
                      unit={label}
                      items={data.products
                        .filter((p) => p.unit === selected?.unit)
                        .map((p) => ({ key: p.key, label: p.product, detail: p.skus.join(", "), delivered: p.delivered, rto_received: p.rto_received }))}
                    />
                  </TabsContent>
                  <TabsContent value="skus" className="space-y-5">
                    <SkuTable data={data} />
                    <Charts
                      noun="SKU"
                      unit={label}
                      items={rows.map((r) => ({ key: r.key, label: r.sku, detail: r.product, delivered: r.delivered, rto_received: r.rto_received }))}
                    />
                  </TabsContent>
                  <TabsContent value="courier">
                    <CourierSkuTable data={data} />
                  </TabsContent>
                  <TabsContent value="exceptions">
                    <Exceptions data={data} />
                  </TabsContent>
                </Tabs>
                <CourierDailyChart daily={data.courier.daily} />
                <DailyTrendChart daily={data.daily} unit={label} />
                <Reconciliation data={data} />
              </div>
            )
          }}
        </QueryStates>
      )}
    </div>
  )
}
