import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"

import { apiClient } from "@/lib/api-client"
import type { ApiResponse, PaginatedResponse } from "@/types/api"
import type {
  ShopifyRecoveryCsvImportPreview,
  ShopifyRecoveryExecution,
  ShopifyRecoveryScanDetail,
  ShopifyRecoveryScanSummary,
} from "@/types/shopify-recovery"

const BASE = "/shopify-recovery"

/** `queued`/`running` are the only statuses a poll should keep refetching
 * for -- mirrors `services/amazon-sales.ts`'s report-poll pattern. */
function isActiveStatus(status: string | undefined): boolean {
  return status === "queued" || status === "running"
}

export function useStartRecoveryScan(integrationId: string) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: async (
      input: { dateFrom?: string; dateTo?: string } = {}
    ): Promise<ShopifyRecoveryScanSummary> => {
      const response = await apiClient.post<ApiResponse<ShopifyRecoveryScanSummary>>(
        `${BASE}/${integrationId}/scans`,
        { date_from: input.dateFrom, date_to: input.dateTo }
      )
      if (!response.data.data) throw new Error("Scan could not be started.")
      return response.data.data
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["shopify-recovery", "scans", "list"] })
    },
  })
}

async function fetchRecoveryScan(scanId: string): Promise<ShopifyRecoveryScanDetail> {
  const response = await apiClient.get<ApiResponse<ShopifyRecoveryScanDetail>>(
    `${BASE}/scans/${scanId}`
  )
  if (!response.data.data) throw new Error("Scan not found.")
  return response.data.data
}

/** Polls (`refetchInterval`) while the scan is still `queued`/`running`,
 * same pattern as `services/amazon-sales.ts:useAmazonReportPoll`. Stops
 * on `completed`/`failed`/`scope_denied`. */
export function useRecoveryScan(scanId: string | null) {
  return useQuery({
    queryKey: ["shopify-recovery", "scans", scanId],
    queryFn: () => fetchRecoveryScan(scanId!),
    enabled: Boolean(scanId),
    refetchInterval: (query) => (isActiveStatus(query.state.data?.status) ? 4000 : false),
  })
}

interface ScanListParams {
  page: number
  pageSize: number
}

async function fetchRecoveryScans(
  params: ScanListParams
): Promise<PaginatedResponse<ShopifyRecoveryScanSummary>> {
  const response = await apiClient.get<PaginatedResponse<ShopifyRecoveryScanSummary>>(
    `${BASE}/scans`,
    { params: { page: params.page, page_size: params.pageSize } }
  )
  return response.data
}

export function useRecoveryScans(params: ScanListParams) {
  return useQuery({
    queryKey: ["shopify-recovery", "scans", "list", params],
    queryFn: () => fetchRecoveryScans(params),
    placeholderData: (previous) => previous,
  })
}

/** Reads a CSV's columns on the server WITHOUT importing anything --
 * mirrors `services/remittance.ts:usePreviewUpload`. */
export function useRecoveryScanCsvPreview(integrationId: string) {
  return useMutation({
    mutationFn: async (file: File): Promise<ShopifyRecoveryCsvImportPreview> => {
      const form = new FormData()
      form.append("file", file)
      const response = await apiClient.post<ApiResponse<ShopifyRecoveryCsvImportPreview>>(
        `${BASE}/${integrationId}/scans/csv-import/preview`,
        form,
        { timeout: 60_000 }
      )
      if (!response.data.data) throw new Error("CSV preview failed.")
      return response.data.data
    },
  })
}

interface CsvImportInput {
  file: File
  /** Optional `YYYY-MM-DD` (or any format the CSV cells themselves
   * accept) declaring the export's intended date range -- see
   * `app/api/v1/endpoints/shopify_recovery.py:import_csv_scan`'s
   * `expected_start_date`/`expected_end_date` form fields. Omitting
   * either means the resulting scan's `coverage_verified` cannot be
   * `true` (see `shopify_historical_csv_import.validate_coverage`). */
  expectedStartDate?: string
  expectedEndDate?: string
}

export function useRecoveryScanCsvImport(integrationId: string) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: async (input: CsvImportInput): Promise<ShopifyRecoveryScanSummary> => {
      const form = new FormData()
      form.append("file", input.file)
      if (input.expectedStartDate) form.append("expected_start_date", input.expectedStartDate)
      if (input.expectedEndDate) form.append("expected_end_date", input.expectedEndDate)
      const response = await apiClient.post<ApiResponse<ShopifyRecoveryScanSummary>>(
        `${BASE}/${integrationId}/scans/csv-import`,
        form,
        { timeout: 60_000 }
      )
      if (!response.data.data) throw new Error("CSV import failed.")
      return response.data.data
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["shopify-recovery", "scans", "list"] })
    },
  })
}

export function useStartRecoveryExecution(scanId: string) {
  return useMutation({
    mutationFn: async (input: {
      externalIds: string[]
      confirmationPhrase: string
    }): Promise<ShopifyRecoveryExecution> => {
      const response = await apiClient.post<ApiResponse<ShopifyRecoveryExecution>>(
        `${BASE}/scans/${scanId}/executions`,
        {
          external_ids: input.externalIds,
          confirm: true,
          confirmation_phrase: input.confirmationPhrase,
        }
      )
      if (!response.data.data) throw new Error("Recovery execution could not be started.")
      return response.data.data
    },
  })
}

async function fetchRecoveryExecution(executionId: string): Promise<ShopifyRecoveryExecution> {
  const response = await apiClient.get<ApiResponse<ShopifyRecoveryExecution>>(
    `${BASE}/executions/${executionId}`
  )
  if (!response.data.data) throw new Error("Execution not found.")
  return response.data.data
}

/** Polls while the execution is `queued`/`running` -- same shape as
 * `useRecoveryScan` above. */
export function useRecoveryExecution(executionId: string | null) {
  return useQuery({
    queryKey: ["shopify-recovery", "executions", executionId],
    queryFn: () => fetchRecoveryExecution(executionId!),
    enabled: Boolean(executionId),
    refetchInterval: (query) => (isActiveStatus(query.state.data?.status) ? 3000 : false),
  })
}

/** Blob download of a scan's report -- same pattern as
 * `services/orders.ts:downloadOrdersExport`. */
export async function downloadRecoveryReport(
  scanId: string,
  format: "json" | "csv" = "json"
): Promise<void> {
  const response = await apiClient.get(`${BASE}/scans/${scanId}/report`, {
    params: { format },
    responseType: "blob",
  })
  const url = window.URL.createObjectURL(new Blob([response.data]))
  const link = document.createElement("a")
  link.href = url
  link.download = `shopify-recovery-scan-${scanId}.${format}`
  document.body.appendChild(link)
  link.click()
  link.remove()
  window.URL.revokeObjectURL(url)
}
