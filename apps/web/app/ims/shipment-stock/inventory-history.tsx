"use client"

import * as React from "react"
import { Loader2 } from "lucide-react"

import { fmt, useDebounced } from "@/components/ims/common"
import { DataTable, type DataTableColumn } from "@/components/shared/data-table"
import { FilterBar, type DateRangeValue } from "@/components/shared/filter-bar"
import { PaginationBar } from "@/components/shared/pagination-bar"
import { QueryStates } from "@/components/shared/query-states"
import { Badge } from "@/components/ui/badge"
import { formatDateTime } from "@/lib/format"
import { istDateKey } from "@/lib/ist-date"
import { useMovementHistory } from "@/services/ims-shipment-stock"
import type { ShipmentMovementRecord } from "@/types/ims-shipment-stock"

const MOVEMENT_OPTIONS = [
  { label: "Deductions", value: "deduction" },
  { label: "RTO additions", value: "restoration" },
]

function MovementBadge({ kind }: { kind: ShipmentMovementRecord["kind"] }) {
  return kind === "deduction" ? (
    <Badge variant="outline" className="border-red-300 text-red-700 dark:text-red-300">
      Deduction
    </Badge>
  ) : (
    <Badge variant="outline" className="border-emerald-300 text-emerald-700 dark:text-emerald-300">
      RTO Addition
    </Badge>
  )
}

const COLUMNS: DataTableColumn<ShipmentMovementRecord>[] = [
  {
    id: "date",
    header: "Date",
    className: "whitespace-nowrap text-xs",
    cell: (r) => (r.occurred_at ? formatDateTime(r.occurred_at) : "—"),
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
  { id: "product", header: "Product", className: "max-w-[260px] truncate", cell: (r) => r.product },
  { id: "sku", header: "SKU", className: "font-mono text-xs", cell: (r) => r.sku ?? "—" },
  { id: "movement", header: "Movement", cell: (r) => <MovementBadge kind={r.kind} /> },
  {
    id: "quantity",
    header: <span className="block text-right">Quantity</span>,
    className: "text-right tabular-nums",
    cell: (r) => (
      <span className={r.quantity_change < 0 ? "font-medium text-red-600" : "font-medium text-emerald-600"}>
        {r.quantity_change < 0 ? "−" : "+"}
        {fmt(r.quantity)}
        <span className="text-muted-foreground ml-1 text-xs font-normal">{r.count_unit}</span>
      </span>
    ),
  },
  { id: "warehouse", header: "Warehouse", cell: (r) => r.warehouse_code },
  { id: "courier", header: "Courier", cell: (r) => r.courier ?? "—" },
]

/** One chronological list of what actually moved in Warehouse 402: units deducted
 * by courier pickups and units added back by confirmed RTO receipts. Every filter,
 * the search and the paging run on the server. */
export function InventoryHistory() {
  const [search, setSearch] = React.useState("")
  const [kind, setKind] = React.useState<string | undefined>()
  const [range, setRange] = React.useState<DateRangeValue>({})
  const [page, setPage] = React.useState(1)
  const [pageSize, setPageSize] = React.useState(25)
  const q = useDebounced(search.trim(), 400)

  const query = useMovementHistory({
    q,
    kind: kind as "deduction" | "restoration" | undefined,
    date_from: range.from ? istDateKey(range.from) : undefined,
    date_to: range.to ? istDateKey(range.to) : undefined,
    page,
    page_size: pageSize,
  })
  const filtered = Boolean(q || kind || range.from || range.to)
  const refreshing = query.isFetching && !query.isLoading

  return (
    <div className="flex flex-col gap-4">
      <FilterBar
        searchValue={search}
        onSearchChange={(v) => {
          setSearch(v)
          setPage(1)
        }}
        searchPlaceholder="Search order, AWB, product or SKU"
        statusValue={kind}
        onStatusChange={(v) => {
          setKind(v)
          setPage(1)
        }}
        statusOptions={MOVEMENT_OPTIONS}
        statusLabel="Movements"
        dateRange={range}
        onDateRangeChange={(r) => {
          setRange(r)
          setPage(1)
        }}
      />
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
        isEmpty={(d) => d.items.length === 0}
        emptyTitle={filtered ? "No movements match these filters" : "No inventory movements recorded yet."}
        emptyDescription={
          filtered
            ? "Try adjusting your search or filters."
            : "Stock moves here only when Warehouse 402 automation deducts a picked-up parcel or a returned parcel is received. Today's courier shipments and their expected units are under \"Today's shipments\"."
        }
      >
        {(d) => (
          <div className={refreshing ? "pointer-events-none opacity-50 transition-opacity" : undefined}>
            <p className="text-muted-foreground mb-2 text-xs">
              {fmt(d.totals.deducted_units)} units deducted · {fmt(d.totals.added_units)} units added back
              {filtered ? " (for the current filters)" : ""}
            </p>
            <DataTable columns={COLUMNS} data={d.items} rowKey={(r) => r.ledger_id} />
            <PaginationBar
              meta={{
                page: d.page,
                page_size: d.page_size,
                total_items: d.total_items,
                total_pages: Math.max(1, Math.ceil(d.total_items / d.page_size)),
              }}
              onPageChange={setPage}
              pageSizeOptions={[10, 25, 50, 100]}
              onPageSizeChange={(n) => {
                setPageSize(n)
                setPage(1)
              }}
            />
          </div>
        )}
      </QueryStates>
    </div>
  )
}
