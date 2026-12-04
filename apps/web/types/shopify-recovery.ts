// Mirrors app/schemas/shopify_recovery.py and app/models/shopify_recovery.py

export type ShopifyRecoveryScanStatus =
  | "queued"
  | "running"
  | "completed"
  | "failed"
  | "scope_denied"

export type ShopifyRecoveryScanSource = "shopify_api" | "csv_import"

export type ShopifyRecoveryExecutionStatus = "queued" | "running" | "completed" | "failed"

export type RecoveryClassificationBucket = "confirmed_safe" | "needs_review" | "excluded"

export interface ShopifyRecoveryScanSummary {
  id: string
  integration_id: string
  status: ShopifyRecoveryScanStatus
  source: ShopifyRecoveryScanSource
  date_from: string | null
  date_to: string | null
  started_at: string | null
  completed_at: string | null
  scopes_verified: boolean
  /** True only when full-history coverage was independently
   * established: for `shopify_api`, a passing scope check AND a crawl
   * that wasn't capped at MAX_PAGES; for `csv_import`, a passing
   * `shopify_historical_csv_import.validate_coverage` file-level check
   * (never defaulted to `True` just because verification couldn't be
   * performed). This is the field the recovery-execution endpoint
   * gates on -- NOT `scopes_verified`, which is always `False` for a
   * `csv_import` scan. */
  coverage_verified: boolean
  /** Human-readable reason coverage could/couldn't be verified --
   * always present when `coverage_verified` is `false`, or for any
   * `csv_import` scan either way. */
  coverage_note: string | null
  scan_incomplete: boolean
  shopify_total_orders_scanned: number
  oms_total_shopify_orders: number
  missing_count: number
  confirmed_safe_count: number
  needs_review_count: number
  excluded_count: number
  error_message: string | null
  csv_upload_filename: string | null
  created_at: string
  updated_at: string
}

/** One row of `ScanResult.missing_order_details` (see
 * `app/services/shopify_recovery_service.py:build_order_detail`) --
 * `reason` is only ever present once an order has been classified into
 * `needs_review`/`excluded` (see `classify_missing_orders`).
 */
export interface ShopifyRecoveryOrderDetail {
  external_id: string
  order_number: string | null
  in_shopify: boolean
  in_oms: boolean
  shopify_created_at: string | null
  shopify_updated_at: string | null
  financial_status: string | null
  fulfillment_status: string | null
  is_cancelled: boolean | null
  oms_status: string | null
  oms_updated_at: string | null
  sync_error_count: number
  sync_error_types: string[]
  sync_error_message_prefixes: string[]
  reason?: string
}

/** Same shape as `_scan_result_to_report` in
 * `app/tasks/shopify_recovery_tasks.py` -- stored verbatim on
 * `ShopifyRecoveryScan.result_report`. */
export interface ShopifyRecoveryResultReport {
  shopify_total_orders_scanned: number
  scan_incomplete: boolean
  oms_total_shopify_orders: number
  missing_ids: string[]
  missing_by_month: Record<string, number>
  missing_order_details: ShopifyRecoveryOrderDetail[]
  classification: Record<RecoveryClassificationBucket, ShopifyRecoveryOrderDetail[]>
  duplicate_order_number_candidates: Record<string, string[]>
  oms_only_ids: string[]
}

export interface ShopifyRecoveryScanDetail extends ShopifyRecoveryScanSummary {
  granted_scopes: string[] | null
  missing_by_month: Record<string, number> | null
  duplicate_order_number_candidates: Record<string, string[]> | null
  result_report: ShopifyRecoveryResultReport | null
}

export interface ShopifyRecoveryCsvField {
  field: string
  label: string
  template_header: string
}

export interface ShopifyRecoveryCsvImportPreview {
  headers: string[]
  suggested_mapping: Record<string, string>
  fields: ShopifyRecoveryCsvField[]
  missing: string[]
  ambiguous: Record<string, string[]>
  ignored: string[]
  sample_rows: string[][]
  can_import: boolean
  problems: string[]
  total_rows: number
  forced_needs_review_count: number
}

export interface ShopifyRecoveryExecution {
  id: string
  scan_id: string
  integration_id: string
  status: ShopifyRecoveryExecutionStatus
  requested_external_ids: string[]
  started_at: string | null
  completed_at: string | null
  created_count: number
  updated_count: number
  failed_count: number
  skipped_already_present_count: number
  recovered_ids: string[] | null
  still_missing_ids: string[] | null
  already_present_ids: string[] | null
  /** `[external_id, "ExceptionType: message"]` pairs -- never the raw
   * order payload (see `ShopifyRecoveryExecution.failures`'s own
   * docstring). */
  failures: [string, string][] | null
  confirmation_phrase_matched: boolean
  error_message: string | null
  created_at: string
  updated_at: string
}

/** The literal the user must type verbatim before "Confirm & Recover"
 * enables -- must match `CONFIRMATION_PHRASE` in
 * `app/api/v1/endpoints/shopify_recovery.py` exactly, since the server
 * re-validates it and rejects with 400 on any mismatch. */
export const RECOVERY_CONFIRMATION_PHRASE = "RECOVER MISSING ORDERS"

/** Verbatim banner text per the implementation plan (section 7) --
 * shown whenever `isRecoveryCoverageIncomplete` is true for the scan. */
export const RECOVERY_SCOPE_INCOMPLETE_BANNER_TEXT =
  "Historical coverage incomplete — Shopify read_all_orders permission required or a complete historical export must be provided."

/** The real signal for "this scan's recovery is gated" -- mirrors the
 * backend's own gate (`app/api/v1/endpoints/shopify_recovery.py:
 * start_execution` rejects with 400 when `not scan.coverage_verified`).
 * Deliberately NOT keyed off `scopes_verified` alone: that field is
 * always `False` for a `csv_import` scan (no OAuth call is ever made
 * for one) and would otherwise make every CSV-sourced recovery look
 * "incomplete" even when `coverage_verified` is `True`. Use
 * `scan.coverage_note` alongside `RECOVERY_SCOPE_INCOMPLETE_BANNER_TEXT`
 * to tell the user the scan-specific reason, not just the generic
 * banner. */
export function isRecoveryCoverageIncomplete(
  scan: Pick<ShopifyRecoveryScanSummary, "coverage_verified">
): boolean {
  return scan.coverage_verified === false
}
