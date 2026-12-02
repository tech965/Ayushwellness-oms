"use client"

import * as React from "react"
import axios from "axios"
import { ChevronDown, ChevronRight, RefreshCw } from "lucide-react"

import { fmt, Pager, SimpleSelect, useDebounced, WarehouseBadge } from "@/components/ims/common"
import { PageHeader } from "@/components/shared/page-header"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { getApiErrorMessage } from "@/lib/api-client"
import { formatDateTime } from "@/lib/format"
import { useDeliveredCouriers, useDeliveredShipments, useShipmentTimeline } from "@/services/ims"
import type { DeliveredShipmentRow, DeliveredShipments, DeliveredStatusGroup } from "@/types/ims"

const NA = "Not available"
const PAGE_SIZE = 25
const ORDER_ITEMS_NOTE = "Product and quantity come from the order's items; parcel contents are not separately recorded."

const GROUPS: { value: DeliveredStatusGroup; label: string }[] = [
  { value: "dispatched", label: "Dispatched" },
  { value: "in_transit", label: "In Transit" },
  { value: "out_for_delivery", label: "Out for Delivery" },
  { value: "delivered", label: "Delivered" },
  { value: "ndr", label: "NDR" },
  { value: "rto", label: "RTO" },
  { value: "pending", label: "Pending pickup" },
  { value: "cancelled", label: "Cancelled" },
]
const GROUP_LABEL = Object.fromEntries(GROUPS.map((g) => [g.value, g.label])) as Record<DeliveredStatusGroup, string>

const DISPATCH_SOURCE: Record<DeliveredShipmentRow["dispatch_date_source"], string | null> = {
  pickup_scan: null,
  first_later_scan: "No pickup scan recorded; first later tracking scan shown",
  shipment_record: "From the shipment record; no tracking scan stored",
  not_available: null,
}

/** One clear message per failure type instead of a generic error. */
function describeLoadError(error: unknown): { title: string; detail: string } {
  const status = axios.isAxiosError(error) ? error.response?.status : undefined
  if (status === 401)
    return { title: "Your session has expired", detail: "Please sign in again to view Stock Delivered." }
  if (status === 403)
    return { title: "No access", detail: "Your account needs the Inventory (ims.read) permission to view Stock Delivered." }
  if (status === 404)
    return {
      title: "Stock Delivered is not available on this server",
      detail: "The API server does not have this feature (it is probably running older code). Restart it with the current code.",
    }
  if (axios.isAxiosError(error) && !error.response)
    return { title: "Cannot reach the API server", detail: "Check that the backend is running and reachable." }
  return { title: "Could not load shipments", detail: getApiErrorMessage(error) }
}

/**
 * Why tracking updates may not be arriving, or null when the integration is
 * connected or syncing. A sync "error" has its own banner with the details.
 */
function trackingUnavailableReason(source: DeliveredShipments["tracking_source"] | undefined): string | null {
  if (source === undefined) return null // not loaded yet
  if (source === null) return "The Shiprocket integration is not set up"
  if (source.status === "disconnected") return "The Shiprocket integration is disconnected"
  if (source.status === "disabled") return "The Shiprocket integration is disabled"
  return null
}

function emptyMessage(filtered: boolean, source: DeliveredShipments["tracking_source"]): { title: string; detail: string | null } {
  if (filtered) return { title: "No shipments match these filters.", detail: null }
  const title = "No shipment records yet."
  if (trackingUnavailableReason(source) || source?.status === "error")
    return { title, detail: "Tracking is also unavailable, so this does not mean that no shipments exist." }
  return { title, detail: "Shipments will appear here once their records are stored." }
}

function dateText(value: string | null) {
  return value ? formatDateTime(value) : NA
}

function Timeline({ shipmentId }: { shipmentId: string }) {
  const query = useShipmentTimeline(shipmentId, true)
  if (query.isLoading) return <p className="text-muted-foreground text-sm">Loading tracking history…</p>
  if (query.isError) {
    const e = describeLoadError(query.error)
    return <p role="alert" className="text-destructive text-sm">{e.title}: {e.detail}</p>
  }
  const events = query.data?.events ?? []
  if (!events.length) return <p className="text-muted-foreground text-sm">No tracking events have been recorded for this shipment.</p>
  return (
    <ol className="border-l pl-4">
      {events.map((e, i) => (
        <li key={i} className="relative pb-3 last:pb-0">
          <span className="bg-primary absolute top-1.5 -left-[1.3rem] size-2 rounded-full" />
          <div className="text-sm font-medium">{e.status || NA}</div>
          <div className="text-muted-foreground text-xs">
            {dateText(e.event_timestamp)}
            {e.location ? ` · ${e.location}` : ""}
            {e.courier_name ? ` · ${e.courier_name}` : ""}
          </div>
          {e.description && e.description !== e.status && <div className="text-xs">{e.description}</div>}
        </li>
      ))}
    </ol>
  )
}

function Contents({ row }: { row: DeliveredShipmentRow }) {
  if (!row.lines.length) return <span className="text-muted-foreground">{NA}</span>
  if (!row.contents_from_order_items)
    return (
      <div>
        <Badge variant="outline" className="border-amber-500 text-amber-700">Contents unverified</Badge>
        <div className="text-muted-foreground mt-1 text-xs">
          Order has {row.shipments_for_order} shipments; parcel contents are not recorded.
        </div>
      </div>
    )
  return (
    <div>
      <ul className="space-y-0.5">
        {row.lines.map((l) => (
          <li key={l.sku + l.product_name}>
            {l.product_name}
            {!l.in_catalogue && <span className="text-muted-foreground text-xs"> (not linked to a catalogue product)</span>}
          </li>
        ))}
      </ul>
      <Badge variant="outline" className="text-muted-foreground mt-1" title={ORDER_ITEMS_NOTE}>Based on order items</Badge>
    </div>
  )
}

function ShipmentRow({ row }: { row: DeliveredShipmentRow }) {
  const [open, setOpen] = React.useState(false)
  const note = DISPATCH_SOURCE[row.dispatch_date_source]
  return (
    <>
      <TableRow>
        <TableCell className="align-top">
          <Button variant="ghost" size="icon" className="size-7" onClick={() => setOpen((o) => !o)} aria-expanded={open} aria-label={`Tracking timeline for ${row.awb ?? "shipment"}`}>
            {open ? <ChevronDown className="size-4" /> : <ChevronRight className="size-4" />}
          </Button>
        </TableCell>
        <TableCell className="align-top font-medium">{row.order_number ?? NA}</TableCell>
        <TableCell className="align-top text-sm"><Contents row={row} /></TableCell>
        <TableCell className="text-right align-top tabular-nums">
          {row.contents_from_order_items ? (
            <ul className="space-y-0.5">{row.lines.map((l) => <li key={l.sku + l.product_name}>{fmt(l.quantity)}</li>)}</ul>
          ) : (
            <span className="text-muted-foreground text-xs">Unverified</span>
          )}
        </TableCell>
        <TableCell className="align-top"><WarehouseBadge code={row.warehouse_code} /></TableCell>
        <TableCell className="align-top font-mono text-xs">{row.awb ?? NA}</TableCell>
        <TableCell className="align-top">{row.courier_name ?? NA}</TableCell>
        <TableCell className="align-top whitespace-nowrap">
          {dateText(row.dispatch_date)}
          {note && <div className="text-muted-foreground text-[0.7rem]" title={note}>approx.</div>}
        </TableCell>
        <TableCell className="align-top whitespace-nowrap">{dateText(row.delivered_date)}</TableCell>
        <TableCell className="align-top">
          <Badge variant="outline">{GROUP_LABEL[row.status_group]}</Badge>
          {row.latest_event?.description && (
            <div className="text-muted-foreground mt-1 max-w-56 truncate text-xs" title={row.latest_event.description}>
              {row.latest_event.description}
            </div>
          )}
        </TableCell>
      </TableRow>
      {open && (
        <TableRow className="bg-muted/30 hover:bg-muted/30">
          <TableCell />
          <TableCell colSpan={9} className="space-y-3 py-3">
            <dl className="grid gap-x-6 gap-y-1 text-sm sm:grid-cols-2 lg:grid-cols-4">
              <div><dt className="text-muted-foreground text-xs">Shipment created</dt><dd>{dateText(row.shipment_created_at)}</dd></div>
              <div><dt className="text-muted-foreground text-xs">Dispatch / pickup</dt><dd>{dateText(row.dispatch_date)}{note && <span className="text-muted-foreground block text-xs">{note}</span>}</dd></div>
              <div><dt className="text-muted-foreground text-xs">Expected delivery</dt><dd>{dateText(row.expected_delivery_date)}</dd></div>
              <div><dt className="text-muted-foreground text-xs">Current location</dt><dd>{row.current_location ?? NA}</dd></div>
            </dl>
            {row.contents_from_order_items && <p className="text-muted-foreground text-xs">{ORDER_ITEMS_NOTE}</p>}
            {!row.contents_from_order_items && row.lines.length > 0 && (
              <div className="text-sm">
                <div className="text-muted-foreground text-xs">Whole order (ordered quantities, not this parcel)</div>
                <ul>{row.lines.map((l) => <li key={l.sku + l.product_name}>{l.product_name}: {fmt(l.quantity)} ordered</li>)}</ul>
              </div>
            )}
            <Timeline shipmentId={row.shipment_id} />
          </TableCell>
        </TableRow>
      )}
    </>
  )
}

export default function StockDeliveredPage() {
  const [q, setQ] = React.useState("")
  const [status, setStatus] = React.useState<string>()
  const [courier, setCourier] = React.useState<string>()
  const [dateField, setDateField] = React.useState("dispatch")
  const [from, setFrom] = React.useState("")
  const [to, setTo] = React.useState("")
  const [page, setPage] = React.useState(1)
  const dq = useDebounced(q)
  const reset = () => setPage(1)

  const query = useDeliveredShipments({
    q: dq, status, courier_id: courier, date_field: dateField, date_from: from, date_to: to, page, page_size: PAGE_SIZE,
  })
  const couriers = useDeliveredCouriers()
  const data = query.data
  const source = data?.tracking_source
  const unavailable = trackingUnavailableReason(source)
  // The date field on its own filters nothing until a date is chosen.
  const filtered = Boolean(dq.trim() || status || courier || from || to)

  return (
    <div className="space-y-4">
      <PageHeader
        title="Stock Delivered"
        description="Customer shipments from warehouse 402, from the tracking data already stored by the Shiprocket integration. Read-only: nothing here changes stock."
        actions={
          <Button variant="outline" onClick={() => query.refetch()} disabled={query.isFetching}>
            <RefreshCw className={`size-4 ${query.isFetching ? "animate-spin" : ""}`} /> Refresh
          </Button>
        }
      />

      {source && source.status === "error" && (
        <p role="alert" className="rounded-md border border-amber-500/50 bg-amber-50 p-3 text-sm text-amber-900 dark:bg-amber-950/30 dark:text-amber-200">
          The latest Shiprocket sync or connection check failed
          {source.last_failure_at ? ` at ${formatDateTime(source.last_failure_at)}` : ""}. Statuses below may be out of date
          {source.last_successful_sync_at ? ` (last success ${formatDateTime(source.last_successful_sync_at)})` : ""}.
          {source.last_failure_message ? ` Last recorded error: ${source.last_failure_message.replace(/\.+$/, "")}.` : ""}
        </p>
      )}

      {unavailable && (
        <p role="status" className="rounded-md border border-amber-500/50 bg-amber-50 p-3 text-sm text-amber-900 dark:bg-amber-950/30 dark:text-amber-200">
          {unavailable}. Only records already stored are shown, and their statuses may be out of date.
        </p>
      )}

      <div className="grid grid-cols-2 gap-2 sm:grid-cols-4 xl:grid-cols-8">
        {GROUPS.map((g) => (
          <button
            key={g.value}
            type="button"
            aria-pressed={status === g.value}
            onClick={() => { setStatus(status === g.value ? undefined : g.value); reset() }}
            className={`bg-card rounded-md border p-3 text-left transition-colors hover:border-primary/60 ${status === g.value ? "border-primary ring-primary ring-1" : ""}`}
          >
            <div className="text-muted-foreground text-xs">{g.label}</div>
            <div className="text-xl font-semibold tabular-nums">{data ? fmt(data.summary[g.value]) : "—"}</div>
          </button>
        ))}
      </div>

      <div className="flex flex-wrap gap-3">
        <Input className="w-64" placeholder="Order, product or AWB" value={q} onChange={(e) => { setQ(e.target.value); reset() }} />
        <div className="w-44">
          <SimpleSelect allLabel="All statuses" value={status} onChange={(v) => { setStatus(v); reset() }} options={GROUPS.map((g) => ({ value: g.value, label: g.label }))} />
        </div>
        <div className="w-44">
          <SimpleSelect allLabel="All couriers" value={courier} onChange={(v) => { setCourier(v); reset() }} options={(couriers.data?.items ?? []).map((c) => ({ value: c.id, label: c.name }))} />
        </div>
        <div className="w-40">
          <SimpleSelect value={dateField} onChange={(v) => { setDateField(v ?? "dispatch"); reset() }} options={[{ value: "dispatch", label: "Dispatch date" }, { value: "delivered", label: "Delivery date" }]} />
        </div>
        <Input type="date" className="w-40" aria-label="From date" value={from} onChange={(e) => { setFrom(e.target.value); reset() }} />
        <Input type="date" className="w-40" aria-label="To date" value={to} onChange={(e) => { setTo(e.target.value); reset() }} />
      </div>

      {query.isError ? (
        (() => {
          const e = describeLoadError(query.error)
          return (
            <div role="alert" className="border-destructive/40 rounded-md border p-4">
              <p className="text-destructive font-medium">{e.title}</p>
              <p className="text-muted-foreground text-sm">{e.detail}</p>
              <Button variant="outline" size="sm" className="mt-2" onClick={() => query.refetch()}>Try again</Button>
            </div>
          )
        })()
      ) : query.isLoading || !data ? (
        <p className="text-muted-foreground text-sm">Loading shipments…</p>
      ) : data.items.length === 0 ? (
        (() => {
          const empty = emptyMessage(filtered, data.tracking_source)
          return (
            <div className="text-muted-foreground rounded-md border p-6 text-center text-sm">
              <p>{empty.title}</p>
              {empty.detail && <p className="mt-1 text-xs">{empty.detail}</p>}
            </div>
          )
        })()
      ) : (
        <div className="space-y-3">
          <div className="bg-card overflow-x-auto rounded-md border">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead className="w-8" />
                  <TableHead>Order</TableHead>
                  <TableHead>Product</TableHead>
                  <TableHead className="text-right">Quantity</TableHead>
                  <TableHead>Warehouse</TableHead>
                  <TableHead>AWB</TableHead>
                  <TableHead>Courier</TableHead>
                  <TableHead>Dispatch Date</TableHead>
                  <TableHead>Delivery Date</TableHead>
                  <TableHead>Status</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {data.items.map((row) => <ShipmentRow key={row.shipment_id} row={row} />)}
              </TableBody>
            </Table>
          </div>
          <Pager page={page} pageSize={data.page_size} total={data.total_items} onPage={setPage} />
        </div>
      )}
    </div>
  )
}
