"use client"

import * as React from "react"
import Link from "next/link"
import {
  Activity,
  AlertTriangle,
  ArrowLeftRight,
  Barcode,
  CheckCircle2,
  Layers,
  Leaf,
  Package,
  PackageX,
  Sparkles,
  Tags,
  Warehouse,
} from "lucide-react"

import {
  AdjustmentAnalytics,
  BalanceTrend,
  CategoryStock,
  MovementChart,
  RtoAnalytics,
  StockHealthDonut,
  TopProducts,
  WarehouseComparison,
} from "@/components/ims/analytics/charts"
import { BarList, ChartCard, ChartNotice } from "@/components/ims/analytics/shared"
import { fmt, SimpleSelect, StockBadge, useDebounced, WarehouseBadge, WarehouseSelect } from "@/components/ims/common"
import { PageHeader } from "@/components/shared/page-header"
import { QueryStates } from "@/components/shared/query-states"
import { StatTile } from "@/components/shared/stat-tile"
import { Alert, AlertDescription } from "@/components/ui/alert"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Skeleton } from "@/components/ui/skeleton"
import { getApiErrorMessage } from "@/lib/api-client"
import { formatDateTime } from "@/lib/format"
import { useDashboard } from "@/services/ims"
import { useImsAnalytics } from "@/services/ims-analytics"
import { MOVEMENT_LABELS } from "@/types/ims"

/** The IMS business day is IST. */
function istDay(daysAgo = 0) {
  return new Date(Date.now() + 5.5 * 3600_000 - daysAgo * 86400_000).toISOString().slice(0, 10)
}

const PRESETS = [7, 30, 90]

function Section({ title, description, children }: { title: string; description?: string; children: React.ReactNode }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base font-semibold tracking-tight">{title}</CardTitle>
        {description && <CardDescription className="text-xs">{description}</CardDescription>}
      </CardHeader>
      <CardContent>{children}</CardContent>
    </Card>
  )
}

const Empty = ({ text }: { text: string }) => <p className="text-muted-foreground py-6 text-center text-sm">{text}</p>

function Field({ label, htmlFor, children }: { label: string; htmlFor?: string; children: React.ReactNode }) {
  return (
    <div className="min-w-0 space-y-1">
      <Label htmlFor={htmlFor} className="text-muted-foreground text-xs">{label}</Label>
      {children}
    </div>
  )
}

export default function ImsDashboardPage() {
  const [warehouseId, setWarehouseId] = React.useState<string>()
  const [category, setCategory] = React.useState<string>()
  const [q, setQ] = React.useState("")
  const [dateFrom, setDateFrom] = React.useState(() => istDay(29))
  const [dateTo, setDateTo] = React.useState(() => istDay())
  const [granularity, setGranularity] = React.useState("day")
  const [unit, setUnit] = React.useState<string>()
  const dq = useDebounced(q)

  // One filter set for every figure on the page.
  const filters = { warehouse_id: warehouseId, category, q: dq, date_from: dateFrom, date_to: dateTo }
  const query = useDashboard(filters)
  const analytics = useImsAnalytics({ ...filters, granularity, unit })
  const a = analytics.data
  const unitLabel = a?.units.find((u) => u.key === a.filters.unit)?.label ?? ""

  return (
    <div className="space-y-6">
      <PageHeader title="Inventory Dashboard" description="Stock position, movement and returns across warehouses, from the inventory ledger." />

      <Card>
        <CardContent className="space-y-3 pt-4">
          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4 2xl:grid-cols-7">
            <Field label="Warehouse">
              <WarehouseSelect includeAll value={warehouseId} onChange={setWarehouseId} />
            </Field>
            <Field label="Category">
              <SimpleSelect
                className="min-w-0"
                allLabel="All categories"
                value={category}
                onChange={setCategory}
                options={(query.data?.categories ?? []).map((c) => ({ label: c, value: c }))}
              />
            </Field>
            <Field label="Product" htmlFor="dash-product">
              <Input id="dash-product" placeholder="Product" value={q} onChange={(e) => setQ(e.target.value)} />
            </Field>
            <Field label="From" htmlFor="dash-from">
              <Input id="dash-from" type="date" value={dateFrom} max={dateTo} onChange={(e) => e.target.value && setDateFrom(e.target.value)} />
            </Field>
            <Field label="To" htmlFor="dash-to">
              <Input id="dash-to" type="date" value={dateTo} max={istDay()} onChange={(e) => e.target.value && setDateTo(e.target.value)} />
            </Field>
            <Field label="Group by">
              <SimpleSelect
                className="min-w-0"
                value={granularity}
                onChange={(v) => setGranularity(v ?? "day")}
                options={[{ label: "Daily", value: "day" }, { label: "Weekly", value: "week" }, { label: "Monthly", value: "month" }]}
              />
            </Field>
            <Field label="Stock unit (quantity charts)">
              <SimpleSelect
                className="min-w-0"
                value={a?.filters.unit ?? unit}
                onChange={setUnit}
                placeholder="No approved unit"
                options={(a?.units ?? []).map((u) => ({ label: u.approved ? `${u.label} (${u.products})` : u.label, value: u.key }))}
              />
            </Field>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-muted-foreground text-xs">Range:</span>
            {PRESETS.map((days) => (
              <Button
                key={days}
                size="sm"
                variant={dateFrom === istDay(days - 1) && dateTo === istDay() ? "default" : "outline"}
                className="h-7 px-2.5 text-xs"
                onClick={() => { setDateFrom(istDay(days - 1)); setDateTo(istDay()) }}
              >
                Last {days} days
              </Button>
            ))}
            {analytics.isFetching && <span className="text-muted-foreground text-xs" role="status">Updating charts…</span>}
          </div>
        </CardContent>
      </Card>

      <QueryStates
        isLoading={query.isLoading}
        isError={query.isError}
        error={query.error}
        data={query.data}
        onRetry={() => query.refetch()}
      >
        {(d) => (
          <>
            {d.warnings.map((w) => (
              <Alert key={w}>
                <AlertDescription>{w}</AlertDescription>
              </Alert>
            ))}

            <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
              <StatTile label="All Products" value={d.catalog ? fmt(d.catalog.total_products) : "—"} icon={Package} accent="slate" href="/ims/products" />
              <StatTile label="Active Products" value={d.catalog ? fmt(d.catalog.active_products) : "—"} icon={Package} accent="blue" href="/ims/products" />
              <StatTile label="Product Categories" value={d.catalog ? fmt(d.catalog.categories) : "—"} icon={Tags} accent="violet" href="/ims/categories" />
              <StatTile
                label="Total SKUs"
                value={d.catalog ? fmt(d.catalog.total_skus) : "—"}
                icon={Barcode}
                accent="slate"
                subtext={d.catalog && d.catalog.missing_sku_variants > 0 ? `${d.catalog.missing_sku_variants} variants missing SKU` : undefined}
                href="/ims/skus"
              />
              <StatTile label="Healthy Products" value={a ? fmt(a.health.healthy) : "—"} icon={CheckCircle2} accent="emerald" href="/ims/stock" />
              <StatTile label="Low Stock Products" value={a ? fmt(a.health.low_stock) : "—"} icon={AlertTriangle} accent="amber" href="/ims/stock" />
              <StatTile label="Out of Stock Products" value={a ? fmt(a.health.out_of_stock) : "—"} icon={PackageX} accent="orange" href="/ims/stock" />
              <StatTile label="Recent Stock Movements" value={fmt(d.cards.recent_stock_movements)} icon={Activity} accent="violet" subtext={`${d.filters.date_from} → ${d.filters.date_to}`} href="/ims/history" />
              <StatTile label="Total Warehouses" value={fmt(d.cards.total_warehouses)} icon={Warehouse} accent="blue" subtext={`${d.cards.active_warehouses} active`} href="/ims/warehouses" />
            </div>

            {analytics.isError && !a ? (
              <Alert variant="destructive">
                <AlertDescription className="flex flex-wrap items-center gap-3">
                  Charts could not be loaded: {getApiErrorMessage(analytics.error)}
                  <Button size="sm" variant="outline" onClick={() => analytics.refetch()}>Try again</Button>
                </AlertDescription>
              </Alert>
            ) : !a ? (
              <div className="grid gap-4 lg:grid-cols-2" aria-label="Loading charts">
                <Skeleton className="h-80" />
                <Skeleton className="h-80" />
              </div>
            ) : (
              <>
                {analytics.isError && (
                  <Alert variant="destructive">
                    <AlertDescription>
                      The charts below are from the previous filters. {getApiErrorMessage(analytics.error)}
                    </AlertDescription>
                  </Alert>
                )}

                <section aria-label="Stock by unit" className="space-y-2">
                  <h2 className="text-sm font-semibold">Stock by unit</h2>
                  {a.units.length === 0 ? (
                    <ChartNotice title="No inventory items yet" reason="No inventory item matches these filters." className="py-4" />
                  ) : (
                    <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4 xl:grid-cols-6">
                      {a.units.map((u) => (
                        <button
                          key={u.key}
                          type="button"
                          onClick={() => setUnit(u.key)}
                          aria-pressed={a.filters.unit === u.key}
                          className={`bg-card rounded-lg border p-3 text-left transition-colors hover:border-primary/60 ${a.filters.unit === u.key ? "border-primary ring-primary ring-1" : ""}`}
                        >
                          <span className="text-muted-foreground block text-xs">{u.label}</span>
                          <span className="block text-xl font-semibold">{u.quantity === null ? "No record" : fmt(u.quantity)}</span>
                          <span className="text-muted-foreground block text-xs">{u.products} product{u.products === 1 ? "" : "s"}</span>
                        </button>
                      ))}
                    </div>
                  )}
                  {a.unapproved.products > 0 && (
                    <p className="text-muted-foreground text-xs">
                      <strong>{fmt(a.unapproved.products)}</strong> product{a.unapproved.products === 1 ? " has" : "s have"} no approved counting unit, so
                      {a.unapproved.products === 1 ? " it is" : " each is"} shown on its own in the units it was recorded in and is never added to another product.{" "}
                      <Link href="/ims/shipment-stock" className="text-primary underline-offset-2 hover:underline">Approve units</Link>
                    </p>
                  )}
                </section>

                <div className="grid gap-4 2xl:grid-cols-2">
                  <MovementChart data={a} unit={unitLabel} />
                  <BalanceTrend data={a} unit={unitLabel} />
                </div>
                <div className="grid gap-4 lg:grid-cols-2">
                  <StockHealthDonut data={a} />
                  <WarehouseComparison data={a} unit={unitLabel} />
                </div>
                <CategoryStock data={a} unit={unitLabel} />
                <TopProducts data={a} unit={unitLabel} />
                <RtoAnalytics data={a} unit={unitLabel} />
                <AdjustmentAnalytics data={a} unit={unitLabel} />
              </>
            )}

            <Section title="Categories" description="Click a category to see its full stock table.">
              <div className="grid gap-4 sm:grid-cols-3">
                {[
                  { name: "Herbal Masala", icon: Leaf },
                  { name: "Ayurvedic Products", icon: Sparkles },
                  { name: "Nutraceutical Products", icon: Tags },
                ].map(({ name, icon: Icon }) => {
                  const found = a?.health.categories.find((c) => c.category === name)
                  return (
                    <Link key={name} href={`/ims/stock?category=${encodeURIComponent(name)}`} className="hover:border-primary/40 block rounded-lg border p-4 transition-colors">
                      <div className="flex items-center gap-2 font-semibold">
                        <Icon className="text-muted-foreground size-4" /> {name}
                      </div>
                      <p className="text-muted-foreground mt-2 text-sm">
                        {!a ? "—" : found ? `${fmt(found.products)} product${found.products === 1 ? "" : "s"} in the IMS` : "No product recorded yet"}
                      </p>
                    </Link>
                  )
                })}
              </div>
            </Section>

            {a && (
              <ChartCard title="Products by category" description="Number of finished products recorded in the IMS. Quantities are not combined across units.">
                {a.health.categories.length === 0 ? (
                  <Empty text="No category stock yet." />
                ) : (
                  <BarList unit="products" rows={a.health.categories.map((c) => ({ key: c.category, label: c.category, value: c.products }))} />
                )}
              </ChartCard>
            )}

            {Object.keys(d.cards.packaging_stock_by_unit).length > 0 && (
              <div className="flex flex-wrap items-center gap-2 text-sm">
                <Layers className="text-muted-foreground size-4" />
                <span className="text-muted-foreground">Packaging on hand (never combined):</span>
                {Object.entries(d.cards.packaging_stock_by_unit).map(([u, n]) => (
                  <Badge key={u} variant="outline" className="tabular-nums">
                    {u}: {fmt(n)}
                  </Badge>
                ))}
              </div>
            )}

            <Section title="Warehouse overview" description="Per-location products and packaging. Compare quantities in the warehouse comparison above, one unit at a time.">
              <div className="grid gap-4 md:grid-cols-2 xl:grid-cols-4">
                {d.warehouses.map((w) => (
                  <Link key={w.id} href={`/ims/warehouses?focus=${w.id}`} className="block">
                    <div className={`hover:border-primary/40 h-full rounded-lg border p-4 transition-colors ${w.code === "402" ? "border-primary/60" : ""} ${w.is_active ? "" : "opacity-60"}`}>
                      <div className="flex items-start justify-between">
                        <div>
                          <div className="font-semibold">{w.name}</div>
                          <WarehouseBadge code={w.code} />
                        </div>
                        {!w.is_active && <Badge variant="outline">Inactive</Badge>}
                      </div>
                      <dl className="mt-3 grid grid-cols-2 gap-y-1 text-sm">
                        <dt className="text-muted-foreground">Products</dt>
                        <dd className="text-right tabular-nums">{fmt(w.distinct_products)}</dd>
                        <dt className="text-muted-foreground">Low stock</dt>
                        <dd className="text-right tabular-nums">{fmt(w.low_stock_count)}</dd>
                      </dl>
                      {Object.keys(w.packaging_quantity_by_unit).length > 0 && (
                        <div className="mt-2 flex flex-wrap gap-1">
                          {Object.entries(w.packaging_quantity_by_unit).map(([u, n]) => (
                            <Badge key={u} variant="secondary" className="text-[0.65rem] tabular-nums">
                              {u} {fmt(n)}
                            </Badge>
                          ))}
                        </div>
                      )}
                      <p className="text-muted-foreground mt-3 text-xs">
                        {w.last_activity ? `Last activity ${formatDateTime(w.last_activity)}` : "No activity yet"} ·{" "}
                        {w.movements_in_range} movements in range
                      </p>
                    </div>
                  </Link>
                ))}
              </div>
            </Section>

            <div className="grid gap-6 lg:grid-cols-2">
              <Section title="Low-stock products" description="Current position; each quantity is in that product's own unit.">
                {d.low_stock.length === 0 ? <Empty text="Nothing is running low." /> : <StockList rows={d.low_stock} status="low_stock" />}
              </Section>
              <Section title="Out-of-stock products" description="Current position.">
                {d.out_of_stock.length === 0 ? <Empty text="Nothing is out of stock." /> : <StockList rows={d.out_of_stock} status="out_of_stock" />}
              </Section>
            </div>

            <div className="grid gap-6 xl:grid-cols-3">
              <Section title="Recent transfers">
                {d.recent_transfers.length === 0 ? (
                  <Empty text="No transfers in range." />
                ) : (
                  d.recent_transfers.map((t) => (
                    <div key={t.id} className="flex items-center justify-between border-b py-2 text-sm last:border-0">
                      <div>
                        <div className="flex items-center gap-1 font-medium">
                          {t.source.code} <ArrowLeftRight className="size-3" /> {t.destination.code}
                        </div>
                        <div className="text-muted-foreground text-xs">{t.reference_no}</div>
                      </div>
                      <LineSummary lines={t.lines} />
                    </div>
                  ))
                )}
              </Section>
              <Section title="Recent returns">
                {d.recent_returns.length === 0 ? (
                  <Empty text="No returns in range." />
                ) : (
                  d.recent_returns.map((r) => (
                    <div key={r.id} className="flex items-center justify-between border-b py-2 text-sm last:border-0">
                      <div>
                        <div className="font-medium">
                          {r.party?.name} → {r.warehouse.code}
                        </div>
                        <div className="text-muted-foreground text-xs">{r.reference_no}</div>
                      </div>
                      <LineSummary lines={r.lines} />
                    </div>
                  ))
                )}
              </Section>
              <Section title="Recent adjustments">
                {d.recent_adjustments.length === 0 ? (
                  <Empty text="No adjustments in range." />
                ) : (
                  d.recent_adjustments.map((x) => (
                    <div key={x.id} className="flex items-center justify-between border-b py-2 text-sm last:border-0">
                      <div>
                        <div className="font-medium">{x.item.name}</div>
                        <div className="text-muted-foreground text-xs">
                          {MOVEMENT_LABELS[x.adjustment_type] ?? x.adjustment_type} · {x.warehouse.code} · {x.reason}
                        </div>
                      </div>
                      <span className={`tabular-nums ${x.direction === "out" ? "text-red-600" : "text-emerald-600"}`}>
                        {x.direction === "out" ? "−" : "+"}
                        {fmt(x.quantity)}
                      </span>
                    </div>
                  ))
                )}
              </Section>
            </div>
          </>
        )}
      </QueryStates>
    </div>
  )
}

/** One line shows its quantity; several products are never added together. */
function LineSummary({ lines }: { lines: { quantity: number }[] | undefined }) {
  if (!lines) return <span className="text-muted-foreground text-xs">—</span>
  return <span className="tabular-nums">{lines.length === 1 ? fmt(lines[0].quantity) : `${lines.length} items`}</span>
}

function StockList({
  rows,
  status,
}: {
  rows: { id: string; name: string; sku: string | null; unit: string | null; total: number }[]
  status: "low_stock" | "out_of_stock"
}) {
  return (
    <div>
      {rows.map((r) => (
        <div key={r.id} className="flex items-center justify-between gap-2 border-b py-2 text-sm last:border-0">
          <div className="min-w-0">
            <div className="truncate font-medium">{r.name}</div>
            <div className="text-muted-foreground text-xs">{r.unit ?? ""}</div>
          </div>
          <div className="flex items-center gap-2">
            <span className="tabular-nums">{fmt(r.total)}</span>
            <StockBadge status={status} />
          </div>
        </div>
      ))}
    </div>
  )
}
