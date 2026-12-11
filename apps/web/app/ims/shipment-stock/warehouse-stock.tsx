"use client"

import * as React from "react"

import { fmt } from "@/components/ims/common"
import { DataTable, type DataTableColumn } from "@/components/shared/data-table"
import { QueryStates } from "@/components/shared/query-states"
import { Badge } from "@/components/ui/badge"
import { Input } from "@/components/ui/input"
import { istDateKey } from "@/lib/ist-date"
import { useWarehouseStock } from "@/services/ims-shipment-stock"
import type { WarehouseStockRow } from "@/types/ims-shipment-stock"

const COLUMNS: DataTableColumn<WarehouseStockRow>[] = [
  {
    id: "product",
    header: "Product",
    cell: (r) => (
      <span className="inline-flex items-center gap-1.5">
        {r.product ?? r.name}
        {!r.in_sku_table && <Badge variant="secondary">Not in SKU table</Badge>}
      </span>
    ),
  },
  { id: "sku", header: "Stock record SKU", className: "font-mono text-xs", cell: (r) => r.sku ?? "no SKU" },
  {
    id: "balance",
    header: "In stock now",
    className: "text-right tabular-nums",
    cell: (r) => (
      <span className="font-semibold">
        {fmt(r.balance)} <span className="text-muted-foreground text-xs font-normal">{r.unit ?? "units"}</span>
      </span>
    ),
  },
  {
    id: "deducted",
    header: "Deducted (courier)",
    className: "text-right tabular-nums",
    cell: (r) => (r.deducted ? <span className="text-red-600">−{fmt(r.deducted)}</span> : "—"),
  },
  {
    id: "added",
    header: "RTO added back",
    className: "text-right tabular-nums",
    cell: (r) => (r.added ? <span className="text-emerald-600">+{fmt(r.added)}</span> : "—"),
  },
]

/** Warehouse 402 stock per record, in Outers, with the courier automation's
 * deductions and RTO additions of one IST day. */
export function WarehouseStockView() {
  const today = istDateKey(new Date())
  const [day, setDay] = React.useState(today)
  const query = useWarehouseStock(day === today ? undefined : day)
  return (
    <div className="flex flex-col gap-3">
      <div className="flex items-center gap-2">
        <label htmlFor="stock-day" className="text-muted-foreground text-xs">
          Courier movements on
        </label>
        <Input
          id="stock-day"
          type="date"
          className="h-8 w-[150px]"
          value={day}
          max={today}
          onChange={(e) => e.target.value && e.target.value <= today && setDay(e.target.value)}
        />
      </div>
      <QueryStates
        isLoading={query.isLoading}
        isError={query.isError}
        error={query.error}
        data={query.data}
        onRetry={() => void query.refetch()}
        isEmpty={(d) => d.items.length === 0}
        emptyTitle="No stock in Warehouse 402."
      >
        {(d) => (
          <div className="space-y-2">
            <p className="text-muted-foreground text-xs">
              Balance now: <strong>{fmt(d.totals.balance)} Outers</strong> across the SKU-table products. On {d.day}{" "}
              (IST) the courier automation deducted <strong>{fmt(d.totals.deducted)}</strong> and RTO receipts added
              back <strong>{fmt(d.totals.added)}</strong>. Every product is counted in Outers (smallest pack = 1 Outer).
            </p>
            <DataTable columns={COLUMNS} data={d.items} rowKey={(r) => r.item_id} />
          </div>
        )}
      </QueryStates>
    </div>
  )
}
