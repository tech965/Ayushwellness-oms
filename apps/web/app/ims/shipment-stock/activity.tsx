"use client"

import * as React from "react"
import Link from "next/link"
import { toast } from "sonner"

import { ErrorNote, fmt, Pager } from "@/components/ims/common"
import { QueryStates } from "@/components/shared/query-states"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Label } from "@/components/ui/label"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { Textarea } from "@/components/ui/textarea"
import { getApiErrorMessage } from "@/lib/api-client"
import { useAuth } from "@/lib/auth-context"
import { formatDateTime } from "@/lib/format"
import { useCourierActivity, useDismissDelivery, useRetryDelivery, useUnlinkAwb } from "@/services/ims-shipment-stock"
import type { CourierDelivery, LinkedAwb, ReplayResult, WaitingParcel } from "@/types/ims-shipment-stock"

import { LinkDialog } from "./link-dialog"

const MATCH_TEXT: Record<string, string> = {
  unmatched: "No OMS shipment or order matches this AWB.",
  awb_differs_from_order_shipment: "The order's shipment has a different AWB. This may be a second parcel.",
  awb_new_for_confirmed_parcel: "The order's parcel had its contents confirmed before it had an AWB. Check it is this one.",
  ambiguous_multiple_shipments_for_order: "The order has several shipments and none has this AWB.",
  order_resolved_no_shipment_identifier: "The order was found, but the delivery names no parcel.",
  tracking_ingestion_off: "Courier tracking was switched off when this arrived. It was kept, not applied.",
  unlinked_by_staff: "Staff removed the link for this AWB.",
}

const OUTCOME_TEXT: Record<string, string> = { failed: "Failed", unmatched: "Unmatched", stale: "Interrupted" }

const when = (value: string | null) => (value ? formatDateTime(value) : "—")
const problem = (d: CourierDelivery) =>
  d.outcome === "unmatched" ? (MATCH_TEXT[d.reason ?? ""] ?? d.reason) : d.reason

function describeReplay(result: ReplayResult) {
  if (result.failed) toast.error("Applying this delivery failed again.")
  else if (result.applied) toast.success(`${result.applied} courier update(s) applied.`)
  else if (result.skipped) toast.info("This delivery is already being processed.")
  else toast.error(MATCH_TEXT[result.reason ?? ""] ?? "Still no match.")
}

function Section({ title, hint, empty, count, children, footer }: { title: string; hint?: string; empty: string; count: number; children: React.ReactNode; footer?: React.ReactNode }) {
  return (
    <section className="space-y-2" aria-label={title}>
      <h2 className="text-sm font-semibold">{title}</h2>
      {hint && <p className="text-muted-foreground text-xs">{hint}</p>}
      {count === 0 ? (
        <p className="text-muted-foreground rounded-md border border-dashed p-3 text-sm">{empty}</p>
      ) : (
        <div className="bg-card max-h-96 overflow-auto rounded-md border">{children}</div>
      )}
      {footer}
    </section>
  )
}

function Parcels({
  rows,
  action,
  onOpen,
  reasonText,
  statusLabel,
}: {
  rows: WaitingParcel[]
  action: string
  onOpen: (id: string) => void
  reasonText: Record<string, string>
  statusLabel: Record<string, string>
}) {
  return (
    <Table>
      <TableHeader>
        <TableRow>
          <TableHead>Order</TableHead>
          <TableHead>AWB</TableHead>
          <TableHead>Courier status</TableHead>
          <TableHead>Stock state</TableHead>
          <TableHead />
        </TableRow>
      </TableHeader>
      <TableBody>
        {rows.map((row) => (
          <TableRow key={row.shipment_id}>
            <TableCell>{row.order_number ?? "—"}</TableCell>
            <TableCell className="font-mono text-xs">{row.awb ?? "—"}</TableCell>
            <TableCell className="text-xs">{row.courier_status.replaceAll("_", " ")}</TableCell>
            <TableCell className="text-xs">
              {row.stock_status ? (statusLabel[row.stock_status] ?? row.stock_status) : "Not tracked yet"}
              {row.reason_code && <div className="text-muted-foreground">{reasonText[row.reason_code] ?? row.reason_code}</div>}
            </TableCell>
            <TableCell className="text-right">
              <Button size="sm" variant="outline" aria-label={`${action} ${row.awb}`} onClick={() => onOpen(row.shipment_id)}>
                {action.replace(/ of$/, "")}
              </Button>
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  )
}

/** One written reason, then one action. */
function ReasonDialog({
  title,
  description,
  confirmLabel,
  pending,
  error,
  onConfirm,
  onClose,
}: {
  title: string
  description: string
  confirmLabel: string
  pending: boolean
  error: unknown
  onConfirm: (reason: string) => void
  onClose: () => void
}) {
  const [reason, setReason] = React.useState("")
  return (
    <Dialog open onOpenChange={(o) => !o && onClose()}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>{description}</DialogDescription>
        </DialogHeader>
        <div className="space-y-2">
          <Label htmlFor="reason">Reason</Label>
          <Textarea id="reason" value={reason} maxLength={500} onChange={(e) => setReason(e.target.value)} />
          <ErrorNote error={error} />
          <Button disabled={reason.trim().length < 3 || pending} onClick={() => onConfirm(reason.trim())}>
            {confirmLabel}
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  )
}

function DismissDialog({ delivery, onClose }: { delivery: CourierDelivery; onClose: () => void }) {
  const dismiss = useDismissDelivery()
  return (
    <ReasonDialog
      title={`Dismiss ${delivery.awb ?? "this delivery"}`}
      description="Removes it from the review list. The delivery is kept and nothing is applied."
      confirmLabel="Dismiss"
      pending={dismiss.isPending}
      error={dismiss.error}
      onClose={onClose}
      onConfirm={(reason) =>
        dismiss.mutate(
          { webhookEventId: delivery.webhook_event_id, reason },
          { onSuccess: () => { toast.success("Dismissed."); onClose() } }
        )
      }
    />
  )
}

function UnlinkDialog({ linked, onClose }: { linked: LinkedAwb; onClose: () => void }) {
  const unlink = useUnlinkAwb()
  return (
    <ReasonDialog
      title={`Unlink AWB ${linked.awb} from order ${linked.order_number}`}
      description="Removes the AWB and the confirmed contents. Its courier scans are kept but no longer count."
      confirmLabel="Unlink"
      pending={unlink.isPending}
      error={unlink.error}
      onClose={onClose}
      onConfirm={(reason) =>
        unlink.mutate(
          { shipmentId: linked.shipment_id, reason },
          {
            onSuccess: (result) => {
              if (result.oms_box_inventory_was_reduced)
                toast.warning("Unlinked. OMS box inventory had been reduced for this parcel: correct it separately.")
              else toast.success("Unlinked.")
              onClose()
            },
          }
        )
      }
    />
  )
}

export function ActivityTab({
  onOpen,
  reasonText,
  statusLabel,
}: {
  onOpen: (id: string) => void
  reasonText: Record<string, string>
  statusLabel: Record<string, string>
}) {
  const { hasPermission } = useAuth()
  const canWrite = hasPermission("ims.stock.write")
  const canManage = hasPermission("ims.manage")
  const [pages, setPages] = React.useState({ unmatched_page: 1, contents_page: 1, returns_page: 1 })
  const query = useCourierActivity(pages)
  const retry = useRetryDelivery()
  const [linking, setLinking] = React.useState<CourierDelivery | null>(null)
  const [dismissing, setDismissing] = React.useState<CourierDelivery | null>(null)
  const [unlinking, setUnlinking] = React.useState<LinkedAwb | null>(null)
  const shared = { onOpen, reasonText, statusLabel }
  const pager = (key: keyof typeof pages, total: number, size: number) =>
    total > size ? <Pager page={pages[key]} pageSize={size} total={total} onPage={(page) => setPages((p) => ({ ...p, [key]: page }))} /> : null

  return (
    <QueryStates
      isLoading={query.isLoading} isError={query.isError} error={query.error} data={query.data}
      onRetry={() => query.refetch()}
    >
      {(d) => {
        // The web app and the API are deployed separately: an older API sends
        // no `linked` list or page size. Say so instead of failing.
        const linkedRows = d.linked ?? []
        const pageSize = d.page_size ?? 25
        return (
        <div className="space-y-5">
          {!d.linked && (
            <p role="alert" className="rounded-md border border-amber-500/50 bg-amber-50 p-3 text-sm text-amber-900 dark:bg-amber-950/30 dark:text-amber-200">
              The API is running an older version than this page, so some information and actions are missing. Restart or
              redeploy the API, then reload.
            </p>
          )}
          <dl className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-5">
            {(
              [
                ["Deductions", d.counts.deductions],
                ["Restorations", d.counts.restorations],
                ["Contents to confirm", d.counts.pending_contents],
                ["Returns to confirm", d.counts.pending_returns],
                ["Blocked or review", d.counts.blocked + d.counts.needs_review],
                ["Unmatched AWBs", d.counts.unmatched],
                ["Failed deliveries", d.counts.failed],
                ["Interrupted deliveries", d.counts.stale],
                ["Repeats ignored (7 days)", d.counts.duplicates_7_days],
              ] as const
            ).map(([label, value]) => (
              <div key={label} className="bg-card rounded-md border p-2">
                <dt className="text-muted-foreground text-xs">{label}</dt>
                <dd className="text-lg font-semibold tabular-nums">{fmt(value)}</dd>
              </div>
            ))}
          </dl>
          <p className="text-sm">
            <Link href="/ims/history" className="text-primary underline-offset-2 hover:underline">
              Open Inventory History
            </Link>{" "}
            to see every deduction and restoration beside manual entries and transfers.
          </p>

          <Section
            title="Courier deliveries needing review"
            hint="Unmatched, failed and interrupted deliveries. Interrupted ones are also retried automatically, a limited number of times."
            empty="No courier delivery is waiting for review."
            count={d.unmatched.length}
            footer={pager("unmatched_page", d.counts.open_deliveries ?? 0, pageSize)}
          >
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Received</TableHead>
                  <TableHead>Courier / AWB</TableHead>
                  <TableHead>Courier status</TableHead>
                  <TableHead>Problem</TableHead>
                  <TableHead />
                </TableRow>
              </TableHeader>
              <TableBody>
                {d.unmatched.map((u) => (
                  <TableRow key={u.webhook_event_id}>
                    <TableCell className="whitespace-nowrap text-xs">{when(u.received_at)}</TableCell>
                    <TableCell className="text-xs">
                      {u.courier}
                      <div className="font-mono">{u.awb ?? "No AWB"}</div>
                      {u.courier_order && <div className="text-muted-foreground">Courier order {u.courier_order}</div>}
                    </TableCell>
                    <TableCell className="text-xs">
                      {u.courier_status ?? "—"}
                      {(u.deliveries ?? 1) > 1 && <div className="text-muted-foreground">{u.deliveries} deliveries</div>}
                      {(u.attempts ?? 0) > 0 && <div className="text-muted-foreground">{u.attempts} attempt(s)</div>}
                    </TableCell>
                    <TableCell className="max-w-80 text-xs">
                      <Badge variant="outline">{OUTCOME_TEXT[u.outcome] ?? u.outcome}</Badge>
                      <div>{problem(u)}</div>
                    </TableCell>
                    <TableCell className="space-x-2 text-right whitespace-nowrap">
                      {canWrite && (
                        <Button
                          size="sm" variant="outline" disabled={retry.isPending}
                          aria-label={`Retry ${u.awb}`}
                          onClick={() =>
                            retry.mutate(u.webhook_event_id, {
                              onSuccess: describeReplay,
                              onError: (error) => toast.error(getApiErrorMessage(error)),
                            })
                          }
                        >
                          Retry
                        </Button>
                      )}
                      {u.can_link && canManage && (
                        <Button size="sm" variant="outline" aria-label={`Link ${u.awb}`} onClick={() => setLinking(u)}>
                          Link to parcel
                        </Button>
                      )}
                      {canManage && (
                        <Button size="sm" variant="ghost" aria-label={`Dismiss ${u.awb}`} onClick={() => setDismissing(u)}>
                          Dismiss
                        </Button>
                      )}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </Section>

          <Section
            title="Pending parcel-content confirmations"
            empty="No courier parcel is waiting for its contents."
            count={d.pending_contents.length}
            footer={pager("contents_page", d.counts.pending_contents, pageSize)}
          >
            <Parcels rows={d.pending_contents} action={canWrite ? "Confirm contents of" : "View"} {...shared} />
          </Section>

          <Section
            title="Pending RTO return confirmations"
            empty="No deducted parcel is waiting to be counted back in."
            count={d.pending_returns.length}
            footer={pager("returns_page", d.counts.pending_returns, pageSize)}
          >
            <Parcels rows={d.pending_returns} action={canWrite ? "Count return of" : "View"} {...shared} />
          </Section>

          <Section title="AWBs linked by staff" empty="No AWB has been linked by hand." count={linkedRows.length}>
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Linked</TableHead>
                  <TableHead>Order / AWB</TableHead>
                  <TableHead />
                </TableRow>
              </TableHeader>
              <TableBody>
                {linkedRows.map((row) => (
                  <TableRow key={row.shipment_id}>
                    <TableCell className="whitespace-nowrap text-xs">{when(row.linked_at)}</TableCell>
                    <TableCell className="text-xs">{row.order_number} · <span className="font-mono">{row.awb}</span></TableCell>
                    <TableCell className="text-right">
                      {!row.can_unlink ? (
                        <span className="text-muted-foreground text-xs">Stock has moved: cannot unlink</span>
                      ) : canManage ? (
                        <Button size="sm" variant="outline" aria-label={`Unlink ${row.awb}`} onClick={() => setUnlinking(row)}>
                          Unlink
                        </Button>
                      ) : null}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </Section>

          <Section
            title="Recent courier events"
            hint={d.counts.other_source_events ? `${fmt(d.counts.other_source_events)} stored events come from sources that never move warehouse stock (such as manual, imported, test or other couriers) and are not listed.` : undefined}
            empty="No Shiprocket or NimbusPost tracking event has been stored yet."
            count={d.courier_events.length}
          >
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Courier time</TableHead>
                  <TableHead>Courier / status</TableHead>
                  <TableHead>Order / AWB</TableHead>
                  <TableHead>Stock state</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {d.courier_events.map((e, i) => (
                  <TableRow key={`${e.shipment_id}-${e.event_at}-${i}`}>
                    <TableCell className="whitespace-nowrap text-xs">{when(e.event_at)}</TableCell>
                    <TableCell className="text-xs">{e.courier} · {e.status}</TableCell>
                    <TableCell className="text-xs">
                      <button type="button" className="text-primary underline-offset-2 hover:underline" onClick={() => onOpen(e.shipment_id)}>
                        {e.order_number ?? "—"} · {e.awb ?? "—"}
                      </button>
                    </TableCell>
                    <TableCell className="text-xs">
                      {e.stock_status ? (statusLabel[e.stock_status] ?? e.stock_status) : "Not tracked yet"}
                      {e.reason_code && <div className="text-muted-foreground">{reasonText[e.reason_code] ?? e.reason_code}</div>}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </Section>

          <Section title="Recent webhook deliveries" empty="No courier webhook has been received." count={d.webhooks.length}>
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Received</TableHead>
                  <TableHead>Courier / AWB</TableHead>
                  <TableHead>Courier status</TableHead>
                  <TableHead>Result</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {d.webhooks.map((w) => (
                  <TableRow key={w.webhook_event_id}>
                    <TableCell className="whitespace-nowrap text-xs">{when(w.received_at)}</TableCell>
                    <TableCell className="text-xs">{w.courier} · <span className="font-mono">{w.awb ?? "—"}</span></TableCell>
                    <TableCell className="text-xs">{w.courier_status ?? "—"}</TableCell>
                    <TableCell className="text-xs capitalize">{w.outcome}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </Section>
          {linking && <LinkDialog delivery={linking} onClose={() => setLinking(null)} />}
          {dismissing && <DismissDialog delivery={dismissing} onClose={() => setDismissing(null)} />}
          {unlinking && <UnlinkDialog linked={unlinking} onClose={() => setUnlinking(null)} />}
        </div>
        )
      }}
    </QueryStates>
  )
}
