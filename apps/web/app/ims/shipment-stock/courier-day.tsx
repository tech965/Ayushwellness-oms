"use client"

import * as React from "react"
import { ChevronLeft, ChevronRight, Loader2 } from "lucide-react"

import { fmt, useDebounced } from "@/components/ims/common"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { istDateKey } from "@/lib/ist-date"
import { DataTable, type DataTableColumn } from "@/components/shared/data-table"
import { FilterBar } from "@/components/shared/filter-bar"
import { PaginationBar } from "@/components/shared/pagination-bar"
import { QueryStates } from "@/components/shared/query-states"
import { Badge } from "@/components/ui/badge"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { formatDateTime } from "@/lib/format"
import { useActivation, useCourierDay } from "@/services/ims-shipment-stock"
import type { CourierDay, CourierDayMovement, CourierDayRow } from "@/types/ims-shipment-stock"

const STATUS_TEXT: Record<string, string> = {
  picked_up: "Picked up",
  rto_delivered: "RTO delivered",
}

const STOCK_TEXT: Record<CourierDayRow["stock_status"], string> = {
  deducted: "Stock deducted",
  rto_awaiting_receipt: "Deducted · RTO awaiting receipt",
  rto_added: "Deducted · RTO added back",
  rto_added_before_count: "Left before the count · RTO added",
  rto_received_nothing_sellable: "Deducted · RTO received, nothing sellable",
  rto_received_without_deduction: "RTO received (never deducted)",
  not_deducted: "Not deducted",
  no_movement: "No stock movement",
}

const ISSUE_TEXT: Record<CourierDayRow["issues"][number], string> = {
  sku_not_mapped: "No stock rule",
  not_in_sku_table: "Not in SKU table",
  empty_sku: "Line without SKU",
  no_order_lines: "No order lines",
  multi_parcel_order: "Multi-parcel order",
}

function Moves({ items, sign }: { items: CourierDayMovement[]; sign: "−" | "+" }) {
  if (items.length === 0) return <span className="text-muted-foreground">—</span>
  return (
    <ul className="space-y-1">
      {items.map((m, i) => (
        <li key={i} className={sign === "−" ? "text-red-600" : "text-emerald-600"}>
          {sign}
          {fmt(m.quantity)} <span className="text-muted-foreground text-xs">{m.count_unit}</span>{" "}
          <span className="text-foreground font-mono text-xs">{m.sku ?? m.product}</span>
          {m.at && (
            <span className="text-muted-foreground block text-xs">{formatDateTime(m.at)}</span>
          )}
        </li>
      ))}
    </ul>
  )
}

const COLUMNS: DataTableColumn<CourierDayRow>[] = [
  {
    id: "time",
    header: "Picked up (date & time)",
    className: "whitespace-nowrap text-xs",
    cell: (r) => (
      <div>
        {r.picked_up_at ? formatDateTime(r.picked_up_at) : "—"}
        {r.rto_delivered_at && (
          <div className="text-muted-foreground">
            RTO Delivered {formatDateTime(r.rto_delivered_at)}
          </div>
        )}
      </div>
    ),
  },
  {
    id: "order",
    header: "Order",
    cell: (r) => (
      <span className="inline-flex items-center gap-1.5">
        {r.order_number ?? "—"}
        {r.looks_like_test_data && <Badge variant="secondary">Test</Badge>}
      </span>
    ),
  },
  { id: "awb", header: "AWB", className: "font-mono text-xs", cell: (r) => r.awb ?? "—" },
  { id: "courier", header: "Courier", cell: (r) => r.courier ?? "—" },
  {
    id: "warehouse",
    header: "Picked from",
    className: "whitespace-nowrap",
    cell: (r) =>
      r.deducted.length > 0 || r.added.length > 0 ? (
        "Warehouse 402"
      ) : (
        <span className="text-muted-foreground">—</span>
      ),
  },
  {
    id: "products",
    header: "Product · SKU · ordered",
    className: "min-w-[220px]",
    cell: (r) =>
      r.lines.length === 0 ? (
        <span className="text-muted-foreground">—</span>
      ) : (
        <ul className="space-y-0.5 text-sm">
          {r.lines.map((l, i) => (
            <li key={i}>
              <span className="block max-w-[260px] truncate">{l.product}</span>
              <span className="text-muted-foreground font-mono text-xs">
                {l.sku ?? "no SKU"} × {fmt(l.ordered_quantity)}
                {l.in_this_parcel !== null && l.in_this_parcel !== l.ordered_quantity
                  ? ` (${fmt(l.in_this_parcel)} in this parcel)`
                  : ""}
              </span>
            </li>
          ))}
        </ul>
      ),
  },
  {
    id: "expected",
    header: "Expected units",
    cell: (r) =>
      r.expected.length === 0 ? (
        <span className="text-muted-foreground">—</span>
      ) : (
        <ul className="space-y-0.5 text-sm">
          {r.expected.map((e, i) => (
            <li key={i}>
              {fmt(e.units)} <span className="text-muted-foreground text-xs">{e.unit}</span> {e.product}
            </li>
          ))}
        </ul>
      ),
  },
  { id: "deducted", header: "Stock deducted (when)", cell: (r) => <Moves items={r.deducted} sign="−" /> },
  { id: "added", header: "RTO added", cell: (r) => <Moves items={r.added} sign="+" /> },
  {
    id: "stock",
    header: "Stock movement",
    className: "min-w-[170px]",
    cell: (r) => (
      <div className="space-y-1">
        <span className="text-sm">{STOCK_TEXT[r.stock_status]}</span>
        {r.issues.length > 0 && (
          <div className="flex flex-wrap gap-1">
            {r.issues.map((i) => (
              <Badge
                key={i}
                variant="outline"
                className="text-xs"
                title={i === "sku_not_mapped" ? r.unmapped_skus.join(", ") : undefined}
              >
                {ISSUE_TEXT[i]}
              </Badge>
            ))}
          </div>
        )}
      </div>
    ),
  },
]

/** "YYYY-MM-DD" moved by `days` calendar days. */
function shiftDay(day: string, days: number): string {
  const d = new Date(`${day}T00:00:00Z`)
  d.setUTCDate(d.getUTCDate() + days)
  return d.toISOString().slice(0, 10)
}

function DayTotals({ s }: { s: NonNullable<CourierDay["summary"]> }) {
  const cells: [string, string][] = [
    ["Picked Up shipments", fmt(s.picked_up_shipments)],
    ["RTO Delivered shipments", fmt(s.rto_delivered_shipments)],
    ["Stock deducted", `${fmt(s.deductions.units)} units`],
    ["RTO stock added", `${fmt(s.additions.units)} units`],
    ["AWBs not in OMS", fmt(s.unmatched_awbs)],
    ["Held for review", fmt(s.held_shipments?.total ?? 0)],
  ]
  return (
    <dl aria-label="Day totals" className="grid grid-cols-2 gap-2 sm:grid-cols-6">
      {cells.map(([k, v]) => (
        <div key={k} className="bg-card rounded-md border px-3 py-2">
          <dt className="text-muted-foreground text-xs">{k}</dt>
          <dd className="text-base font-semibold tabular-nums">{v}</dd>
        </div>
      ))}
    </dl>
  )
}

/** Shipments (IST day, default today) with a Picked Up or RTO Delivered
 * scan, one row per AWB. Any earlier day can be picked. The courier status is
 * shown as it is; the stock columns are the movements actually recorded. */
export function CourierDayShipments({
  status,
  day: dayProp,
  onDayChange,
}: {
  status?: "picked_up" | "rto_delivered"
  /** The parent can own the day so it stays the same when the view changes. */
  day?: string
  onDayChange?: (day: string) => void
}) {
  const automationOn = useActivation().data?.controls?.warehouse_402_stock
  const today = istDateKey(new Date())
  const [ownDay, setOwnDay] = React.useState(today)
  const day = dayProp ?? ownDay
  const setDay = onDayChange ?? setOwnDay
  const [search, setSearch] = React.useState("")
  const [page, setPage] = React.useState(1)
  const [pageSize, setPageSize] = React.useState(25)
  const q = useDebounced(search.trim(), 400)
  const query = useCourierDay({ status, day: day === today ? undefined : day, q, page, page_size: pageSize })
  const refreshing = query.isFetching && !query.isLoading
  const label = status === "picked_up" ? "Picked Up" : status === "rto_delivered" ? "RTO Delivered" : "Picked Up / RTO Delivered"
  const pick = (next: string) => {
    if (!next || next > today) return
    setDay(next)
    setPage(1)
  }

  return (
    <div className="flex flex-col gap-4">
      <FilterBar
        searchValue={search}
        onSearchChange={(v) => {
          setSearch(v)
          setPage(1)
        }}
        searchPlaceholder="Search order or AWB"
        extra={
        <div className="flex items-center gap-1">
          <Button variant="outline" size="sm" aria-label="Previous day" onClick={() => pick(shiftDay(day, -1))}>
            <ChevronLeft className="size-4" />
          </Button>
          <Input
            type="date"
            aria-label="Day"
            className="h-8 w-[150px]"
            value={day}
            max={today}
            onChange={(e) => pick(e.target.value)}
          />
          <Button
            variant="outline"
            size="sm"
            aria-label="Next day"
            disabled={day >= today}
            onClick={() => pick(shiftDay(day, 1))}
          >
            <ChevronRight className="size-4" />
          </Button>
          {day !== today && (
            <Button variant="ghost" size="sm" onClick={() => pick(today)}>
              Today
            </Button>
          )}
        </div>
        }
      />
      {query.data?.summary && <DayTotals s={query.data.summary} />}
      {refreshing && (
        <div className="text-muted-foreground flex items-center gap-2 text-xs">
          <Loader2 className="size-3.5 animate-spin" />
          Updating results…
        </div>
      )}
      <QueryStates
        isLoading={query.isLoading}
        isError={query.isError}
        error={query.error}
        data={query.data}
        onRetry={() => void query.refetch()}
        isEmpty={(d) => d.items.length === 0 && d.unmatched.length === 0}
        emptyTitle={q ? "No shipments match this search" : `No ${label} shipments on ${day === today ? "today" : day}.`}
      >
        {(d) => (
          <div className={refreshing ? "pointer-events-none space-y-4 opacity-50 transition-opacity" : "space-y-4"}>
            <div>
              <p className="text-muted-foreground mb-2 text-xs">
                {fmt(d.total_items)} {label} {d.total_items === 1 ? "shipment" : "shipments"} on {d.day} (IST, courier
                time). <strong>Expected units</strong> come from each order&apos;s SKUs and the verified SKU table.{" "}
                <strong>Stock deducted</strong> and <strong>RTO added</strong> show only what was actually recorded in
                Warehouse 402
                {automationOn === false ? " — automation is OFF, so nothing is recorded automatically yet." : "."}
              </p>
              <DataTable columns={COLUMNS} data={d.items} rowKey={(r) => r.shipment_id} />
              <PaginationBar
                meta={{
                  page: d.page,
                  page_size: d.page_size,
                  total_items: d.total_items,
                  total_pages: Math.max(1, Math.ceil(d.total_items / d.page_size)),
                }}
                onPageChange={setPage}
                pageSizeOptions={[25, 50, 100, 200]}
                onPageSizeChange={(n) => {
                  setPageSize(n)
                  setPage(1)
                }}
              />
            </div>
            {d.unmatched.length > 0 && (
              <section aria-label="AWBs not found in the OMS" className="bg-card rounded-lg border p-3">
                <h3 className="text-sm font-semibold">AWBs not found in the OMS ({fmt(d.unmatched.length)})</h3>
                <p className="text-muted-foreground mb-2 text-xs">
                  The courier reported these, but no OMS shipment has this AWB, so no stock can move for them.
                </p>
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>Courier date & time</TableHead>
                      <TableHead>Courier</TableHead>
                      <TableHead>AWB</TableHead>
                      <TableHead>Courier order</TableHead>
                      <TableHead>Status</TableHead>
                      <TableHead className="text-right">Updates</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {d.unmatched.map((u) => (
                      <TableRow key={`${u.courier}-${u.awb}-${u.event_at}`}>
                        <TableCell className="whitespace-nowrap text-xs">
                          {formatDateTime(u.event_at)}
                          {!u.time_from_courier && <span className="text-muted-foreground"> (received)</span>}
                        </TableCell>
                        <TableCell>{u.courier}</TableCell>
                        <TableCell className="font-mono text-xs">{u.awb ?? "—"}</TableCell>
                        <TableCell className="font-mono text-xs">{u.courier_order ?? "—"}</TableCell>
                        <TableCell>{STATUS_TEXT[u.latest_status] ?? u.latest_status}</TableCell>
                        <TableCell className="text-right tabular-nums">{fmt(u.deliveries)}</TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </section>
            )}
          </div>
        )}
      </QueryStates>
    </div>
  )
}
