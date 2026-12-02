import * as React from "react"
import { beforeEach, describe, expect, it, vi } from "vitest"
import { screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"

import ImsDeliveryReportPage, { istToday, monthRange } from "@/app/ims/delivery-report/paused-full-report"
import { dailySeries } from "@/components/ims/analytics/delivery-charts"
import { renderWithProviders } from "@/test-utils/render-with-providers"
import type { DeliveryReport } from "@/types/ims-delivery-report"

// jsdom has no layout: charts get a fixed size.
vi.mock("recharts", async (original) => {
  const actual = await original<typeof import("recharts")>()
  return {
    ...actual,
    ResponsiveContainer: ({ children }: { children: React.ReactElement<{ width: number; height: number }> }) =>
      React.cloneElement(children, { width: 600, height: 260 }),
  }
})

const state = vi.hoisted(() => ({
  data: null as unknown,
  calls: [] as { range: Record<string, string>; enabled: boolean }[],
  download: vi.fn(),
}))

vi.mock("@/services/ims-delivery-report", () => ({
  useDeliveryReport: (range: Record<string, string>, enabled: boolean) => {
    state.calls.push({ range, enabled })
    return { isLoading: false, isError: false, error: null, data: state.data, refetch: vi.fn() }
  },
  downloadDeliveryReport: state.download,
}))

const totals = {
  delivered: 13, delivered_no_deduction: 6, rto_sellable: 3, rto_damaged: 2, rto_missing: 1, rto_received: 5, net_delivered: 8, awaiting_receipt: 4,
}
const zero = {
  delivered: 0, delivered_no_deduction: 0, rto_sellable: 0, rto_damaged: 0, rto_missing: 0, rto_received: 0, net_delivered: 0, awaiting_receipt: 0,
}
const row = (sku: string, over: Partial<DeliveryReport["rows"][number]> = {}) => ({
  key: sku, product_key: "p1", sku, sku_attributed: true, product: "Herbal Masala — Paan", unit: "Bottle",
  units_per_pack: [1], delivered_packs: 3, awaiting_packs: 0, kit_component: false, warehouse_code: "402",
  ...totals, ...over,
})
const pack = (sku: string, over: Partial<DeliveryReport["products"][number]["packs"][number]> = {}) => ({
  sku, units_per_pack: [1], delivered_packs: 3, awaiting_packs: 0, kit_component: false, ...over,
})
const product = (key: string, name: string, over: Partial<DeliveryReport["products"][number]> = {}) => ({
  key, product_key: key, product: name, unit: "Bottle", skus: ["SKU-A"], packs: [pack("SKU-A")], kit_component: false,
  unsplit_returns: false, warehouse_code: "402", ...totals, ...over,
})

function report(over: Partial<DeliveryReport> = {}): DeliveryReport {
  return {
    filters: { date_from: "2026-12-01", date_to: "2026-12-01" },
    generated_at: "2026-12-01T12:00:00+05:30",
    warehouse: { code: "402", name: "Office", available: true },
    automation: { active: false, start_at: null },
    units: [{ unit: "Bottle", ...totals }],
    products: [
      product("p1", "Herbal Masala — Paan", {
        skus: ["SKU-A", "SKU-A2", "KIT-1"], unsplit_returns: true, kit_component: true,
        packs: [pack("KIT-1", { delivered_packs: 4, units_per_pack: [2], kit_component: true }), pack("SKU-A", { awaiting_packs: 1 }), pack("SKU-A2", { delivered_packs: 5, units_per_pack: [2, 3] })],
      }),
      product("p2", "Arjuna Plus", { ...zero, skus: ["SKU-Z"], packs: [pack("SKU-Z", { delivered_packs: 0 })] }),
    ],
    rows: [
      row("SKU-A"),
      row("KIT-1", { ...zero, kit_component: true, units_per_pack: [2], delivered_packs: 4 }),
      row("SKU-B + SKU-C", { ...zero, sku_attributed: false, units_per_pack: [], delivered_packs: null, awaiting_packs: null }),
    ],
    daily: [{ date: "2026-12-01", unit: "Bottle", ...totals }],
    monthly: [{ month: "2026-12", unit: "Bottle", ...totals }],
    shipments: { delivered_counted: 2, delivered_with_deduction: 1, delivered_without_deduction: 1, delivered_incomplete: 7, rto_received: 1, courier_rto_delivered: 2, awaiting_receipt: 1, courier_rto_incomplete: 0 },
    incomplete: [{ event: "delivered", code: "unmatched_order", label: "AWB and order number not found in OMS orders", shipments: 7, packs: 9 }],
    exceptions: [{ event: "delivered", code: "unmatched_order", label: "AWB and order number not found in OMS orders", date: "2026-12-01", awb: "AWB-77", order_number: "ORD-77", contents: "SKU-Q × 9" }],
    exceptions_total: 7,
    courier: {
      coverage: { fetched: true, spans: [{ from: "2026-09-01", to: "2026-12-01" }], covers_range: true, needed_from: "2026-10-02", pages: 155, orders: 30708, incomplete_windows: 0, last_fetched_at: "2026-12-01T11:00:00+00:00" },
      parcels: { delivered: 5321, rto_delivered: 2100, rto_in_progress: 40, cancelled: 12, from_courier_snapshot: 7421, split_orders_without_pack_counts: 3 },
      matched: { delivered: 2, rto_delivered: 1, unmatched_awbs: 7418 },
      tracking: { checked: 100, pending: 25 },
      date_sources: { tracking: 100, order_list: 25 },
      date_disagreements: 0,
      skus: [{ sku: "SKU-Q", product: "Courier product Q", approved_conversion: false, delivered_packs: 9, verified_delivered_packs: 0, rto_delivered_packs: 2, rto_in_progress_packs: 1, cancelled_packs: 0 }],
      skus_without_conversion: 1,
      daily: [{ date: "2026-12-01", delivered: 5321, rto_delivered: 2100 }],
    },
    warnings: { delivered_undated: 3, rto_delivered_undated: 0, delivered_dated_by_arrival: 0, delivered_and_returned: 0, unattributed_returns: 1 },
    reconciliation: { rows: [{ product: "Product SKU-A", skus: "SKU-A", unit: "Bottle", delivered: 13, delivered_without_deduction: 0, ledger_delivered_deductions: 13, delivered_difference: 0, rto_sellable: 3, ledger_rto_restorations: 3, rto_difference: 0, ledger_deducted_in_range: 13, ledger_restored_in_range: 3, matched: true }], mismatches: 0, other_warehouse_ledger_rows: 0 },
    ...over,
  }
}

// PAUSED report (delivered + RTO): not shown anywhere; kept for when RTO work resumes.
// The first render loads the chart library, which can take several seconds.
describe("Delivered & RTO Report", { timeout: 20_000 }, () => {
  beforeEach(() => {
    state.data = report()
    state.calls.length = 0
    state.download.mockReset()
  })

  it("uses IST dates and defaults to the current month", () => {
    // 20:00 UTC on 30 November is already 1 December in India.
    expect(istToday(new Date("2026-11-30T20:00:00Z"))).toBe("2026-12-01")
    expect(monthRange("2026-12-17")).toEqual({ date_from: "2026-12-01", date_to: "2026-12-17" })
    expect(monthRange("2027-01-05", 1)).toEqual({ date_from: "2026-12-01", date_to: "2026-12-31" })

    renderWithProviders(<ImsDeliveryReportPage />)
    expect(state.calls[0]).toEqual({ range: monthRange(istToday()), enabled: true })
    expect(screen.getByLabelText("From date")).toHaveValue(monthRange(istToday()).date_from)
  })

  it("shows the totals and, first, one row per parent product for warehouse 402", () => {
    renderWithProviders(<ImsDeliveryReportPage />)
    const tiles = screen.getByLabelText("Totals")
    for (const [label, value] of [
      ["Verified delivered units", "13"],
      ["Total RTO units", "5"],
      ["Net delivered units", "8"],
      ["Damaged / unsellable returns", "2"],
    ]) {
      const card = within(tiles).getByText(label).closest('[data-slot="card"]') as HTMLElement
      expect(within(card).getByText(value)).toBeInTheDocument()
    }
    expect(screen.getByRole("tab", { name: "Product summary" })).toHaveAttribute("aria-selected", "true")
    expect(screen.queryByRole("table", { name: "SKU breakdown" })).not.toBeInTheDocument()
    const table = screen.getByRole("table", { name: "Product summary" })
    for (const head of ["Product name", "Delivered", "Of which no 402 deduction", "RTO sellable", "RTO damaged", "RTO missing", "Net delivered", "Awaiting (not counted)", "Warehouse"])
      expect(within(table).getByRole("columnheader", { name: head })).toBeInTheDocument()
    expect(within(table).queryByRole("columnheader", { name: /order|awb/i })).not.toBeInTheDocument()
    const rows = within(table).getAllByRole("row")
    expect(rows).toHaveLength(4) // header, two products, one total
    expect(rows[1]).toHaveTextContent("Herbal Masala — Paan")
    expect(rows[1]).toHaveTextContent("SKU-A, SKU-A2, KIT-1")
    expect(rows[1]).toHaveTextContent("402")
    expect(rows[1]).toHaveTextContent("not split")
    expect(rows[3]).toHaveTextContent("Total")
  })

  it("keeps pack quantities per SKU and marks kits", () => {
    renderWithProviders(<ImsDeliveryReportPage />)
    const [, first, second] = within(screen.getByRole("table", { name: "Product summary" })).getAllByRole("row")
    const packs = within(first).getAllByRole("listitem").map((li) => li.textContent)
    expect(packs).toEqual([
      "KIT-1: 4 packs × 2kit",
      "SKU-A: 3 packs × 1 · 1 pack awaiting",
      "SKU-A2: 5 packs (units per pack changed)",
    ])
    expect(within(second).queryByRole("listitem")).not.toBeInTheDocument()
    expect(screen.getByText(/do not add pack counts together/)).toBeInTheDocument()
  })

  it("shows the SKU breakdown separately, with SKU charts", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ImsDeliveryReportPage />)
    for (const title of ["Delivered vs RTO by product", "Top delivered products", "Highest RTO products", "Daily delivered and RTO trend"])
      expect(screen.getByRole("heading", { name: title })).toBeInTheDocument()

    await user.click(screen.getByRole("tab", { name: "SKU breakdown" }))

    for (const title of ["Delivered vs RTO by SKU", "Top delivered SKUs", "Highest RTO SKUs", "Daily delivered and RTO trend"])
      expect(screen.getByRole("heading", { name: title })).toBeInTheDocument()
    expect(screen.queryByRole("table", { name: "Product summary" })).not.toBeInTheDocument()
    const rows = within(screen.getByRole("table", { name: "SKU breakdown" })).getAllByRole("row")
    expect(rows).toHaveLength(5) // header, three SKUs, one total
    expect(rows[1]).toHaveTextContent("SKU-A")
    expect(rows[2]).toHaveTextContent("kit")
    expect(rows[3]).toHaveTextContent("not split")
    expect(within(rows[3]).getAllByText("—")).toHaveLength(2) // no pack figures when not split
  })

  it("says what is incomplete and uncounted", () => {
    renderWithProviders(<ImsDeliveryReportPage />)
    expect(screen.getByText(/7 delivered and 0 courier RTO shipment\(s\) are not counted/)).toBeInTheDocument()
    expect(screen.getByLabelText("Incomplete shipments")).toHaveTextContent("not found in OMS orders")
    expect(screen.getByText(/cannot be dated/)).toBeInTheDocument()
    expect(screen.getByText("Warehouse 402 shipment automation is off")).toBeInTheDocument()
    expect(screen.getByText(/courier RTO Delivered, not counted/)).toBeInTheDocument()
    expect(screen.getByText(/matches the inventory ledger/)).toBeInTheDocument()
  })

  it("downloads Excel for the selected dates, with the audit sheet only when asked", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ImsDeliveryReportPage />)
    await user.clear(screen.getByLabelText("From date"))
    await user.type(screen.getByLabelText("From date"), "2025-01-01")

    await user.click(screen.getByRole("button", { name: /download excel/i }))
    expect(state.download).toHaveBeenLastCalledWith({ date_from: "2025-01-01", date_to: istToday() }, false)

    await user.click(screen.getByRole("checkbox", { name: /audit sheet/i }))
    await user.click(screen.getByRole("button", { name: /download excel/i }))
    expect(state.download).toHaveBeenLastCalledWith({ date_from: "2025-01-01", date_to: istToday() }, true)
  })

  it("does not query or export a range that ends before it starts", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ImsDeliveryReportPage />)
    await user.clear(screen.getByLabelText("To date"))
    await user.type(screen.getByLabelText("To date"), "2000-01-01")
    expect(screen.getByRole("alert")).toHaveTextContent("not after the To date")
    expect(screen.getByRole("button", { name: /download excel/i })).toBeDisabled()
    expect(state.calls.at(-1)?.enabled).toBe(false)
  })

  it("says nothing is recorded instead of drawing empty charts", () => {
    state.data = report({
      units: [], products: [], rows: [], daily: [], monthly: [],
      courier: { ...report().courier, skus: [], daily: [] },
    })
    renderWithProviders(<ImsDeliveryReportPage />)
    expect(screen.getByText("No verified deliveries or returns for these dates.")).toBeInTheDocument()
    expect(screen.getByText("No deliveries in these dates.")).toBeInTheDocument()
    expect(screen.getByRole("table", { name: "Product summary" })).toBeInTheDocument()
  })

  it("shows what the courier reports, and its coverage", () => {
    renderWithProviders(<ImsDeliveryReportPage />)
    const tiles = screen.getByLabelText("Courier shipments")
    for (const [label, value] of [
      ["Delivered parcels", "5,321"], ["RTO Delivered parcels", "2,100"], ["RTO in progress", "40"],
      ["Cancelled", "12"], ["Unmatched AWBs", "7,418"],
    ]) {
      const card = within(tiles).getByText(label).closest('[data-slot="card"]') as HTMLElement
      expect(within(card).getByText(value)).toBeInTheDocument()
    }
    expect(screen.getByText("Shiprocket data covers these dates")).toBeInTheDocument()
    expect(screen.getByText(/30,708 orders, 155 pages/)).toBeInTheDocument()
    expect(screen.getByText(/not yet read for 25 parcel/)).toBeInTheDocument()
    expect(screen.getByRole("heading", { name: "Courier parcels per day" })).toBeInTheDocument()
  })

  it("warns when courier data is missing or does not cover the dates", () => {
    const courier = report().courier
    state.data = report({ courier: { ...courier, coverage: { ...courier.coverage, covers_range: false } } })
    const first = renderWithProviders(<ImsDeliveryReportPage />)
    expect(screen.getByText("Shiprocket data does not fully cover these dates")).toBeInTheDocument()
    first.unmount()
    state.data = report({ courier: { ...courier, coverage: { ...courier.coverage, fetched: false } } })
    renderWithProviders(<ImsDeliveryReportPage />)
    expect(screen.getByText("No Shiprocket data has been fetched into this database")).toBeInTheDocument()
  })

  it("opens on the courier packs when nothing is verified yet, and lists exceptions", async () => {
    const user = userEvent.setup()
    state.data = report({ units: [], products: [], rows: [], daily: [], monthly: [] })
    renderWithProviders(<ImsDeliveryReportPage />)
    const packs = screen.getByRole("table", { name: "Shiprocket SKU packs" })
    expect(within(packs).getAllByRole("row")[1]).toHaveTextContent("Courier product Q")
    expect(within(packs).getByText("missing")).toBeInTheDocument()
    expect(screen.getByText(/not stock figures/)).toBeInTheDocument()

    await user.click(screen.getByRole("tab", { name: "Exceptions (7)" }))
    const parcels = screen.getByRole("table", { name: "Exception parcels" })
    expect(within(parcels).getAllByRole("row")[1]).toHaveTextContent("AWB-77")
    expect(within(parcels).getAllByRole("row")[1]).toHaveTextContent("SKU-Q × 9")
    expect(screen.getByRole("note")).toHaveTextContent("Showing 1 of 7 parcels")
  })

  it("fills the quiet days between recorded days in the trend", () => {
    const daily = [
      { date: "2026-02-27", unit: "Bottle", ...totals },
      { date: "2026-03-02", unit: "Bottle", ...totals },
      { date: "2026-03-05", unit: "Jar", ...totals },
    ]
    expect(dailySeries(daily, "Bottle").map((d) => [d.key, d.delivered])).toEqual([
      ["2026-02-27", 13], ["2026-02-28", 0], ["2026-03-01", 0], ["2026-03-02", 13],
    ])
    expect(dailySeries(daily, "Box")).toEqual([])
  })
})
