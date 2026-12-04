import { describe, expect, it, vi } from "vitest"
import { screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"

import { renderWithProviders } from "@/test-utils/render-with-providers"
import { HistoricalRecoveryTab } from "@/components/integrations/historical-recovery-tab"
import { useRecoveryScan, useStartRecoveryScan } from "@/services/shopify-recovery"
import { RECOVERY_SCOPE_INCOMPLETE_BANNER_TEXT } from "@/types/shopify-recovery"
import type {
  ShopifyRecoveryOrderDetail,
  ShopifyRecoveryScanDetail,
} from "@/types/shopify-recovery"

vi.mock("@/services/shopify-recovery", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/services/shopify-recovery")>()
  return {
    ...actual,
    useStartRecoveryScan: vi.fn(),
    useRecoveryScan: vi.fn(),
  }
})

const mockedUseStartRecoveryScan = vi.mocked(useStartRecoveryScan)
const mockedUseRecoveryScan = vi.mocked(useRecoveryScan)

function detail(overrides: Partial<ShopifyRecoveryOrderDetail> = {}): ShopifyRecoveryOrderDetail {
  return {
    external_id: "gid://shopify/Order/1",
    order_number: "#1001",
    in_shopify: true,
    in_oms: false,
    shopify_created_at: "2024-06-01T10:00:00Z",
    shopify_updated_at: "2024-06-01T10:00:00Z",
    financial_status: "paid",
    fulfillment_status: "unfulfilled",
    is_cancelled: false,
    oms_status: null,
    oms_updated_at: null,
    sync_error_count: 0,
    sync_error_types: [],
    sync_error_message_prefixes: [],
    ...overrides,
  }
}

function scanDetail(overrides: Partial<ShopifyRecoveryScanDetail> = {}): ShopifyRecoveryScanDetail {
  const confirmedSafe = detail({ external_id: "order-confirmed-safe", order_number: "#1001" })
  const needsReview = detail({
    external_id: "order-needs-review",
    order_number: "#1002",
    financial_status: "pending",
    reason: "Unrecognized/ambiguous financial_status: 'pending'.",
  })
  const excluded = detail({
    external_id: "order-excluded",
    order_number: "#1003",
    is_cancelled: true,
    reason: "Shopify order is cancelled.",
  })

  return {
    id: "scan-1",
    integration_id: "int-1",
    status: "completed",
    source: "shopify_api",
    date_from: null,
    date_to: null,
    started_at: "2026-12-01T00:00:00Z",
    completed_at: "2026-12-01T00:05:00Z",
    scopes_verified: true,
    coverage_verified: true,
    coverage_note: null,
    scan_incomplete: false,
    shopify_total_orders_scanned: 3,
    oms_total_shopify_orders: 0,
    missing_count: 3,
    confirmed_safe_count: 1,
    needs_review_count: 1,
    excluded_count: 1,
    error_message: null,
    csv_upload_filename: null,
    created_at: "2026-12-01T00:00:00Z",
    updated_at: "2026-12-01T00:05:00Z",
    granted_scopes: ["read_orders", "read_all_orders"],
    missing_by_month: { "2024-06": 3 },
    duplicate_order_number_candidates: {},
    result_report: {
      shopify_total_orders_scanned: 3,
      scan_incomplete: false,
      oms_total_shopify_orders: 0,
      missing_ids: [confirmedSafe.external_id, needsReview.external_id, excluded.external_id],
      missing_by_month: { "2024-06": 3 },
      missing_order_details: [confirmedSafe, needsReview, excluded],
      classification: {
        confirmed_safe: [confirmedSafe],
        needs_review: [needsReview],
        excluded: [excluded],
      },
      duplicate_order_number_candidates: {},
      oms_only_ids: [],
    },
    ...overrides,
  }
}

function queryResult(data: ShopifyRecoveryScanDetail | undefined) {
  return {
    data,
    isLoading: false,
    isError: false,
    error: null,
    refetch: vi.fn(),
  } as unknown as ReturnType<typeof useRecoveryScan>
}

function mutationResult(mutate: ReturnType<typeof vi.fn>) {
  return { mutate, isPending: false } as unknown as ReturnType<typeof useStartRecoveryScan>
}

describe("HistoricalRecoveryTab", () => {
  it("shows the empty state before any scan is run", () => {
    mockedUseStartRecoveryScan.mockReturnValue(mutationResult(vi.fn()))
    mockedUseRecoveryScan.mockReturnValue(queryResult(undefined))

    renderWithProviders(<HistoricalRecoveryTab integrationId="int-1" canExecute={true} />)

    expect(screen.getByText("No scan yet")).toBeInTheDocument()
  })

  it("renders every missing-order row (confirmed_safe, needs_review, excluded) without hiding any of them, and only lets confirmed_safe rows be checked", async () => {
    const scan = scanDetail()
    const mutate = vi.fn((_input, options) => options.onSuccess(scan))
    mockedUseStartRecoveryScan.mockReturnValue(mutationResult(mutate))
    mockedUseRecoveryScan.mockReturnValue(queryResult(scan))
    const user = userEvent.setup()

    renderWithProviders(<HistoricalRecoveryTab integrationId="int-1" canExecute={true} />)
    await user.click(screen.getByRole("button", { name: /Discover Missing Orders/i }))

    // All three rows render -- never hidden, regardless of classification.
    expect(screen.getByText("#1001")).toBeInTheDocument()
    expect(screen.getByText("#1002")).toBeInTheDocument()
    expect(screen.getByText("#1003")).toBeInTheDocument()

    const confirmedSafeCheckbox = screen
      .getByText("#1001")
      .closest("tr")
      ?.querySelector('button[role="checkbox"]')
    const needsReviewCheckbox = screen
      .getByText("#1002")
      .closest("tr")
      ?.querySelector('button[role="checkbox"]')
    const excludedCheckbox = screen
      .getByText("#1003")
      .closest("tr")
      ?.querySelector('button[role="checkbox"]')

    expect(confirmedSafeCheckbox).not.toBeDisabled()
    expect(needsReviewCheckbox).toBeDisabled()
    expect(excludedCheckbox).toBeDisabled()

    // Clicking a disabled checkbox must never select it.
    if (needsReviewCheckbox) await user.click(needsReviewCheckbox)
    const recoverButton = screen.getByRole("button", { name: /Recover Missing Orders/i })
    expect(recoverButton).toBeDisabled()

    if (confirmedSafeCheckbox) await user.click(confirmedSafeCheckbox)
    expect(screen.getByRole("button", { name: "Recover Missing Orders (1)" })).not.toBeDisabled()
  })

  it("renders the exact required scope-incomplete banner text verbatim on a scope_denied scan (scopes_verified false -> coverage_verified false)", async () => {
    const scan = scanDetail({
      status: "scope_denied",
      scopes_verified: false,
      coverage_verified: false,
      coverage_note: "Shopify OAuth scope check failed: read_all_orders was not granted.",
      confirmed_safe_count: 0,
      needs_review_count: 0,
      excluded_count: 0,
      missing_count: 0,
      result_report: null,
      missing_by_month: null,
    })
    const mutate = vi.fn((_input, options) => options.onSuccess(scan))
    mockedUseStartRecoveryScan.mockReturnValue(mutationResult(mutate))
    mockedUseRecoveryScan.mockReturnValue(queryResult(scan))
    const user = userEvent.setup()

    renderWithProviders(<HistoricalRecoveryTab integrationId="int-1" canExecute={true} />)
    await user.click(screen.getByRole("button", { name: /Discover Missing Orders/i }))

    expect(screen.getByText(RECOVERY_SCOPE_INCOMPLETE_BANNER_TEXT)).toBeInTheDocument()
    expect(RECOVERY_SCOPE_INCOMPLETE_BANNER_TEXT).toBe(
      "Historical coverage incomplete — Shopify read_all_orders permission required or a complete historical export must be provided."
    )
    expect(screen.getByTestId("coverage-note")).toHaveTextContent(
      "Shopify OAuth scope check failed: read_all_orders was not granted."
    )
  })

  it("shows the coverage-incomplete banner with its specific coverage_note for a CSV scan with coverage_verified false and scopes_verified false, and disables Recover regardless of confirmed_safe_count", async () => {
    const scan = scanDetail({
      source: "csv_import",
      scopes_verified: false,
      coverage_verified: false,
      coverage_note:
        "No expected_start_date/expected_end_date was declared for this export, so its date range cannot be compared against an expectation -- coverage cannot be verified.",
      confirmed_safe_count: 1,
    })
    const mutate = vi.fn((_input, options) => options.onSuccess(scan))
    mockedUseStartRecoveryScan.mockReturnValue(mutationResult(mutate))
    mockedUseRecoveryScan.mockReturnValue(queryResult(scan))
    const user = userEvent.setup()

    renderWithProviders(<HistoricalRecoveryTab integrationId="int-1" canExecute={true} />)
    await user.click(screen.getByRole("button", { name: /Discover Missing Orders/i }))

    expect(screen.getByText(RECOVERY_SCOPE_INCOMPLETE_BANNER_TEXT)).toBeInTheDocument()
    expect(screen.getByTestId("coverage-note")).toHaveTextContent(
      "No expected_start_date/expected_end_date was declared"
    )

    // Even once a confirmed_safe row is selected, Recover must stay disabled.
    const confirmedSafeCheckbox = screen
      .getByText("#1001")
      .closest("tr")
      ?.querySelector('button[role="checkbox"]')
    if (confirmedSafeCheckbox) await user.click(confirmedSafeCheckbox)
    expect(screen.getByRole("button", { name: /Recover Missing Orders/i })).toBeDisabled()
    expect(screen.getByTestId("recover-disabled-reason")).toBeInTheDocument()
  })

  it("shows no banner and allows Recover for a shopify_api scan with scopes_verified true and coverage_verified true", async () => {
    const scan = scanDetail({ scopes_verified: true, coverage_verified: true, coverage_note: null })
    const mutate = vi.fn((_input, options) => options.onSuccess(scan))
    mockedUseStartRecoveryScan.mockReturnValue(mutationResult(mutate))
    mockedUseRecoveryScan.mockReturnValue(queryResult(scan))
    const user = userEvent.setup()

    renderWithProviders(<HistoricalRecoveryTab integrationId="int-1" canExecute={true} />)
    await user.click(screen.getByRole("button", { name: /Discover Missing Orders/i }))

    expect(screen.queryByTestId("scope-incomplete-banner")).not.toBeInTheDocument()

    const confirmedSafeCheckbox = screen
      .getByText("#1001")
      .closest("tr")
      ?.querySelector('button[role="checkbox"]')
    if (confirmedSafeCheckbox) await user.click(confirmedSafeCheckbox)
    expect(screen.getByRole("button", { name: "Recover Missing Orders (1)" })).not.toBeDisabled()
  })

  it("allows Recover for a csv_import scan with coverage_verified true even though scopes_verified is always false", async () => {
    const scan = scanDetail({
      source: "csv_import",
      scopes_verified: false,
      coverage_verified: true,
      coverage_note:
        "The export's date range (2024-01-01 to 2026-12-01) covers the declared start/end dates.",
    })
    const mutate = vi.fn((_input, options) => options.onSuccess(scan))
    mockedUseStartRecoveryScan.mockReturnValue(mutationResult(mutate))
    mockedUseRecoveryScan.mockReturnValue(queryResult(scan))
    const user = userEvent.setup()

    renderWithProviders(<HistoricalRecoveryTab integrationId="int-1" canExecute={true} />)
    await user.click(screen.getByRole("button", { name: /Discover Missing Orders/i }))

    expect(screen.queryByTestId("scope-incomplete-banner")).not.toBeInTheDocument()

    const confirmedSafeCheckbox = screen
      .getByText("#1001")
      .closest("tr")
      ?.querySelector('button[role="checkbox"]')
    if (confirmedSafeCheckbox) await user.click(confirmedSafeCheckbox)
    expect(screen.getByRole("button", { name: "Recover Missing Orders (1)" })).not.toBeDisabled()
  })

  it("disables every action button when canExecute is false", () => {
    mockedUseStartRecoveryScan.mockReturnValue(mutationResult(vi.fn()))
    mockedUseRecoveryScan.mockReturnValue(queryResult(undefined))

    renderWithProviders(<HistoricalRecoveryTab integrationId="int-1" canExecute={false} />)

    expect(screen.getByRole("button", { name: /Discover Missing Orders/i })).toBeDisabled()
    expect(screen.getByRole("button", { name: /Import Historical CSV/i })).toBeDisabled()
  })
})
