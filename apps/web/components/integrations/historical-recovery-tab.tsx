"use client"

import * as React from "react"
import { AlertTriangle, Download, Search, Upload } from "lucide-react"
import { toast } from "sonner"

import { DataTable, type DataTableColumn } from "@/components/shared/data-table"
import { DateRangePicker, type DateRangeValue } from "@/components/shared/date-range-picker"
import { PaginationBar } from "@/components/shared/pagination-bar"
import { QueryStates } from "@/components/shared/query-states"
import { StatusBadge } from "@/components/shared/status-badge"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { ConfirmRecoveryDialog } from "@/components/integrations/confirm-recovery-dialog"
import { HistoricalCsvImportDialog } from "@/components/integrations/historical-csv-import-dialog"
import { getApiErrorMessage } from "@/lib/api-client"
import { formatDateTime } from "@/lib/format"
import { usePaginationState } from "@/lib/use-pagination"
import {
  downloadRecoveryReport,
  useRecoveryScan,
  useStartRecoveryScan,
} from "@/services/shopify-recovery"
import type {
  RecoveryClassificationBucket,
  ShopifyRecoveryExecution,
  ShopifyRecoveryOrderDetail,
  ShopifyRecoveryScanSummary,
} from "@/types/shopify-recovery"
import {
  isRecoveryCoverageIncomplete,
  RECOVERY_SCOPE_INCOMPLETE_BANNER_TEXT,
} from "@/types/shopify-recovery"

export { RECOVERY_SCOPE_INCOMPLETE_BANNER_TEXT }

interface HistoricalRecoveryTabProps {
  integrationId: string
  /** `shopify_recovery.execute` -- gates every action button (Discover,
   * Import CSV, Recover Missing Orders); the tab itself is already gated
   * one level up by `shopify_recovery.read` (see the integration detail
   * page's `TabsTrigger`).
   */
  canExecute: boolean
}

type RecoveryRowStatus = "not_attempted" | "recovered" | "already_present" | "failed"

/** Row status purely computed client-side from the latest execution run
 * against the current scan -- the scan itself never stores a per-order
 * recovery outcome (only `ShopifyRecoveryExecution` does). */
function recoveryStatusFor(
  externalId: string,
  execution: ShopifyRecoveryExecution | null
): RecoveryRowStatus {
  if (!execution) return "not_attempted"
  if (execution.recovered_ids?.includes(externalId)) return "recovered"
  if (execution.already_present_ids?.includes(externalId)) return "already_present"
  if (execution.still_missing_ids?.includes(externalId)) return "failed"
  return "not_attempted"
}

/** "Historical Order Recovery" tab: discover Shopify orders missing from
 * the OMS (always read-only), optionally via a CSV fallback when
 * `read_all_orders` isn't granted, then recover only the orders this
 * scan itself classified `confirmed_safe` -- gated behind
 * `ConfirmRecoveryDialog`'s two explicit steps. See the implementation
 * plan's section 5/7 for the exact UX this mirrors.
 */
export function HistoricalRecoveryTab({ integrationId, canExecute }: HistoricalRecoveryTabProps) {
  const [dateRange, setDateRange] = React.useState<DateRangeValue>({})
  const [scanId, setScanId] = React.useState<string | null>(null)
  const [selectedIds, setSelectedIds] = React.useState<Set<string>>(new Set())
  const [lastExecution, setLastExecution] = React.useState<ShopifyRecoveryExecution | null>(null)
  const [csvDialogOpen, setCsvDialogOpen] = React.useState(false)
  const [confirmDialogOpen, setConfirmDialogOpen] = React.useState(false)
  const pagination = usePaginationState()

  const startScan = useStartRecoveryScan(integrationId)
  const scanQuery = useRecoveryScan(scanId)
  const scan = scanQuery.data

  function onNewScan(summary: ShopifyRecoveryScanSummary) {
    setScanId(summary.id)
    setSelectedIds(new Set())
    setLastExecution(null)
    pagination.resetPage()
  }

  function discover() {
    startScan.mutate(
      { dateFrom: dateRange.from?.toISOString(), dateTo: dateRange.to?.toISOString() },
      {
        onSuccess: onNewScan,
        onError: (error) => toast.error(getApiErrorMessage(error)),
      }
    )
  }

  const polling = Boolean(scan && (scan.status === "queued" || scan.status === "running"))
  const details = React.useMemo(
    () => scan?.result_report?.missing_order_details ?? [],
    [scan?.result_report?.missing_order_details]
  )
  const classification = scan?.result_report?.classification

  const classificationByExternalId = React.useMemo(() => {
    const map = new Map<string, RecoveryClassificationBucket>()
    if (classification) {
      for (const bucket of Object.keys(classification) as RecoveryClassificationBucket[]) {
        for (const detail of classification[bucket]) {
          map.set(detail.external_id, bucket)
        }
      }
    }
    return map
  }, [classification])

  const pageDetails = details.slice(
    (pagination.page - 1) * pagination.pageSize,
    pagination.page * pagination.pageSize
  )

  function isConfirmedSafe(externalId: string): boolean {
    return classificationByExternalId.get(externalId) === "confirmed_safe"
  }

  const selectedRows = React.useMemo(
    () =>
      details
        .filter((d) => selectedIds.has(d.external_id))
        .map((d) => ({ external_id: d.external_id, order_number: d.order_number })),
    [details, selectedIds]
  )

  const columns: DataTableColumn<ShopifyRecoveryOrderDetail>[] = [
    { id: "external_id", header: "Shopify Order ID", cell: (d) => d.external_id },
    { id: "order_number", header: "Order Number", cell: (d) => d.order_number ?? "—" },
    {
      id: "order_date",
      header: "Order Date",
      cell: (d) => (d.shopify_created_at ? formatDateTime(d.shopify_created_at) : "—"),
    },
    {
      id: "payment_status",
      header: "Payment Status",
      cell: (d) => d.financial_status ?? "—",
    },
    {
      id: "fulfillment_status",
      header: "Fulfillment Status",
      cell: (d) => d.fulfillment_status ?? "—",
    },
    {
      id: "cancellation_status",
      header: "Cancellation Status",
      cell: (d) => (d.is_cancelled === null ? "—" : d.is_cancelled ? "Cancelled" : "Not cancelled"),
    },
    {
      id: "oms_presence",
      header: "OMS Presence",
      cell: (d) => (d.in_oms ? "In OMS" : "Missing"),
    },
    {
      id: "sync_errors",
      header: "Previous Sync Errors",
      cell: (d) =>
        d.sync_error_count > 0
          ? `${d.sync_error_count} (${d.sync_error_types.join(", ")})`
          : "None",
    },
    {
      id: "classification",
      header: "Recovery Classification",
      cell: (d) => {
        const bucket = classificationByExternalId.get(d.external_id)
        return bucket ? (
          <StatusBadge domain="shopify_recovery_classification" status={bucket} />
        ) : (
          "—"
        )
      },
    },
    {
      id: "recovery_status",
      header: "Recovery Status",
      cell: (d) => (
        <StatusBadge
          domain="shopify_recovery_row"
          status={recoveryStatusFor(d.external_id, lastExecution)}
        />
      ),
    },
  ]

  return (
    <div className="flex flex-col gap-4" data-testid="historical-recovery-tab">
      <div className="flex flex-wrap items-center gap-2">
        <DateRangePicker value={dateRange} onChange={setDateRange} />
        <Button
          variant="default"
          size="sm"
          disabled={!canExecute || startScan.isPending || polling}
          onClick={discover}
        >
          <Search className="size-4" />
          {startScan.isPending || polling ? "Scanning..." : "Discover Missing Orders"}
        </Button>
        <Button
          variant="outline"
          size="sm"
          disabled={!canExecute}
          onClick={() => setCsvDialogOpen(true)}
        >
          <Upload className="size-4" />
          Import Historical CSV
        </Button>
      </div>

      {canExecute && (
        <HistoricalCsvImportDialog
          integrationId={integrationId}
          open={csvDialogOpen}
          onOpenChange={setCsvDialogOpen}
          onImported={onNewScan}
        />
      )}

      {!scanId ? (
        <div className="border-border flex flex-col items-center gap-1 rounded-md border border-dashed py-16 text-center">
          <p className="text-foreground text-sm font-medium">No scan yet</p>
          <p className="text-muted-foreground max-w-sm text-sm">
            Run &quot;Discover Missing Orders&quot; or import a historical CSV export to see
            results here.
          </p>
        </div>
      ) : (
        <QueryStates
          isLoading={scanQuery.isLoading}
          isError={scanQuery.isError}
          error={scanQuery.error}
          data={scan}
          onRetry={() => void scanQuery.refetch()}
        >
          {(scan) => {
            if (scan.status === "queued" || scan.status === "running") {
              return (
                <p className="text-muted-foreground text-sm" role="status">
                  Scanning Shopify&apos;s full order history… this can take a while for a
                  large store.
                </p>
              )
            }

            if (scan.status === "failed") {
              return (
                <Alert variant="destructive">
                  <AlertTriangle className="size-4" />
                  <AlertTitle>Scan failed</AlertTitle>
                  <AlertDescription>
                    {scan.error_message ?? "The discovery scan did not complete."}
                  </AlertDescription>
                </Alert>
              )
            }

            // The real gate, matching the backend's own check
            // (`coverage_verified`, not `scopes_verified` -- see
            // `app/api/v1/endpoints/shopify_recovery.py:start_execution`).
            const coverageIncomplete = isRecoveryCoverageIncomplete(scan)
            const report = scan.result_report
            const confirmedSafeCount = scan.confirmed_safe_count

            return (
              <div className="flex flex-col gap-4">
                {coverageIncomplete && (
                  <Alert variant="destructive" data-testid="scope-incomplete-banner">
                    <AlertTriangle className="size-4" />
                    <AlertTitle>Historical coverage incomplete</AlertTitle>
                    <AlertDescription>
                      <p>{RECOVERY_SCOPE_INCOMPLETE_BANNER_TEXT}</p>
                      {scan.coverage_note && (
                        <p data-testid="coverage-note">{scan.coverage_note}</p>
                      )}
                      <p>Use &quot;Import Historical CSV&quot; as the fallback.</p>
                    </AlertDescription>
                  </Alert>
                )}

                <Card>
                  <CardHeader>
                    <CardTitle className="text-sm">Scan results</CardTitle>
                  </CardHeader>
                  <CardContent className="grid grid-cols-2 gap-4 sm:grid-cols-4 lg:grid-cols-7">
                    <Stat label="Scanned" value={scan.shopify_total_orders_scanned} />
                    <Stat label="OMS total" value={scan.oms_total_shopify_orders} />
                    <Stat label="Missing" value={scan.missing_count} />
                    <Stat label="Confirmed safe" value={scan.confirmed_safe_count} />
                    <Stat label="Needs review" value={scan.needs_review_count} />
                    <Stat label="Excluded" value={scan.excluded_count} />
                    <Stat
                      label="Duplicate order # candidates"
                      value={
                        report ? Object.keys(report.duplicate_order_number_candidates).length : 0
                      }
                    />
                  </CardContent>
                </Card>

                {scan.missing_by_month && Object.keys(scan.missing_by_month).length > 0 && (
                  <Card>
                    <CardHeader>
                      <CardTitle className="text-sm">Missing orders by month</CardTitle>
                    </CardHeader>
                    <CardContent className="flex flex-wrap gap-3 text-sm">
                      {Object.entries(scan.missing_by_month).map(([month, count]) => (
                        <span key={month} className="rounded-md border px-2 py-1">
                          <span className="text-muted-foreground">{month}:</span>{" "}
                          <span className="font-medium tabular-nums">{count}</span>
                        </span>
                      ))}
                    </CardContent>
                  </Card>
                )}

                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-col gap-1">
                    <Button
                      disabled={
                        !canExecute ||
                        confirmedSafeCount === 0 ||
                        selectedIds.size === 0 ||
                        coverageIncomplete
                      }
                      title={
                        coverageIncomplete
                          ? "Recovery is disabled until this scan's historical coverage is verified."
                          : undefined
                      }
                      onClick={() => setConfirmDialogOpen(true)}
                    >
                      Recover Missing Orders{selectedIds.size > 0 ? ` (${selectedIds.size})` : ""}
                    </Button>
                    {coverageIncomplete && (
                      <p
                        className="text-muted-foreground text-xs"
                        data-testid="recover-disabled-reason"
                      >
                        Recovery is disabled until this scan&apos;s historical coverage is
                        verified.
                      </p>
                    )}
                  </div>
                  <DownloadReportButtons scanId={scan.id} />
                </div>

                <DataTable
                  columns={columns}
                  data={pageDetails}
                  rowKey={(d) => d.external_id}
                  selection={{
                    selectedIds,
                    isRowSelectable: isConfirmedSafe,
                    onToggle: (id) => {
                      if (!isConfirmedSafe(id)) return
                      setSelectedIds((current) => {
                        const next = new Set(current)
                        if (next.has(id)) next.delete(id)
                        else next.add(id)
                        return next
                      })
                    },
                    onToggleAll: (ids) => {
                      const selectableIds = ids.filter(isConfirmedSafe)
                      setSelectedIds((current) => {
                        const allSelected = selectableIds.every((id) => current.has(id))
                        const next = new Set(current)
                        for (const id of selectableIds) {
                          if (allSelected) next.delete(id)
                          else next.add(id)
                        }
                        return next
                      })
                    },
                  }}
                />
                <PaginationBar
                  meta={{
                    page: pagination.page,
                    page_size: pagination.pageSize,
                    total_items: details.length,
                    total_pages: Math.max(1, Math.ceil(details.length / pagination.pageSize)),
                  }}
                  onPageChange={pagination.setPage}
                />

                <ConfirmRecoveryDialog
                  scanId={scan.id}
                  open={confirmDialogOpen}
                  onOpenChange={setConfirmDialogOpen}
                  rows={selectedRows}
                  coverageVerified={scan.coverage_verified}
                  coverageNote={scan.coverage_note}
                  onDone={() => {
                    setSelectedIds(new Set())
                    void scanQuery.refetch()
                  }}
                  onExecutionFinished={setLastExecution}
                />
              </div>
            )
          }}
        </QueryStates>
      )}
    </div>
  )
}

function DownloadReportButtons({ scanId }: { scanId: string }) {
  const [downloading, setDownloading] = React.useState<"json" | "csv" | null>(null)

  async function download(format: "json" | "csv") {
    setDownloading(format)
    try {
      await downloadRecoveryReport(scanId, format)
    } catch (error) {
      toast.error(getApiErrorMessage(error))
    } finally {
      setDownloading(null)
    }
  }

  return (
    <div className="flex gap-2">
      <Button
        variant="outline"
        size="sm"
        disabled={downloading !== null}
        onClick={() => void download("json")}
      >
        <Download className="size-4" />
        {downloading === "json" ? "Downloading…" : "Download Report (JSON)"}
      </Button>
      <Button
        variant="outline"
        size="sm"
        disabled={downloading !== null}
        onClick={() => void download("csv")}
      >
        <Download className="size-4" />
        {downloading === "csv" ? "Downloading…" : "Download Report (CSV)"}
      </Button>
    </div>
  )
}

function Stat({ label, value }: { label: string; value: number }) {
  return (
    <div>
      <p className="text-muted-foreground text-xs">{label}</p>
      <p className="text-sm font-medium tabular-nums">{value}</p>
    </div>
  )
}
