import * as React from "react"
import { beforeEach, describe, expect, it, vi } from "vitest"
import { screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"

import ImsDashboardPage from "@/app/ims/page"
import { renderWithProviders } from "@/test-utils/render-with-providers"
import type { ImsAnalytics } from "@/types/ims-analytics"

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
  analytics: null as unknown,
  analyticsError: null as unknown,
  dashboardParams: [] as Record<string, unknown>[],
  analyticsParams: [] as Record<string, unknown>[],
}))

const none = (reason: string) => ({ value: null, reason, note: null })
const num = (value: number) => ({ value, reason: null, note: null })
const flows = { inward: 10, outward: null, adjustments_in: 1, adjustments_out: 2, transfers_in: 0, transfers_out: 0, opening_loaded: 0 }

function analytics(over: Partial<ImsAnalytics> = {}): ImsAnalytics {
  return {
    filters: { date_from: "2026-11-01", date_to: "2026-11-30", granularity: "day", warehouse_id: null, category: null, q: null, unit: "finished:bottle" },
    units: [
      { key: "finished:bottle", label: "Bottle", kind: "finished", products: 2, quantity: 145, products_with_records: 2 },
      { key: "finished:jar", label: "Jar", kind: "finished", products: 1, quantity: null, products_with_records: 0 },
    ],
    unapproved: { products: 1, names: ["Mystery Drops"] },
    dispatch_tracking: { tracked: false, active: false, since: null, until: null },
    health: { available: true, reason: null, healthy: 6, low_stock: 3, out_of_stock: 1, no_history: 2, no_threshold: 0, categories: [{ category: "Herbal Masala", products: 3 }] },
    balance: {
      available: true, reason: null, history_start: "2026-11-29",
      periods: [
        { start: "2026-11-28", end: "2026-11-28", has_data: false, opening: null, closing: null, inward: null, outward: null, adjustments_in: null, adjustments_out: null, transfers_in: null, transfers_out: null, opening_loaded: null },
        { start: "2026-11-29", end: "2026-11-29", has_data: true, opening: null, closing: 9, ...flows },
      ],
      totals: { ...flows, opening: null, closing: 9 },
      history: { inward: 11, outward: 2 },
    },
    warehouses: { available: true, reason: null, rows: [
      { id: "w2", code: "251", name: "Royal Palm", quantity: null, highlight: false, selected: null },
      { id: "w4", code: "402", name: "Office", quantity: 105, highlight: true, selected: null },
    ] },
    top_stock: { available: true, reason: null, rows: [{ product: "Arjuna Plus", quantity: 140 }] },
    fastest_moving: { available: false, reason: "Customer dispatches are not recorded in the IMS.", rows: [] },
    adjustments: { available: true, reason: null, rows: [
      { key: "manual", label: "Manual adjustments", added: 2, removed: 4, entries: 2, reason: null },
      { key: "automated", label: "Automated shipment movements", added: null, removed: null, entries: null, reason: "Automation is off." },
    ] },
    rto: {
      initiated: num(5), delivered: num(0), awaiting_oms: num(2),
      awaiting_ims: none("IMS returns are not tracked."), sellable_restored: none("IMS returns are not tracked."), damaged_received: none("IMS returns are not tracked."),
    },
    ...over,
  }
}

const dashboard = {
  filters: { date_from: "2026-11-01", date_to: "2026-11-30" }, warnings: [], categories: ["Herbal Masala"],
  catalog: { total_products: 15, active_products: 14, categories: 3, total_skus: 43, missing_sku_variants: 0, truncated: false, fetched_at: 0 },
  cards: { total_physical_stock: 987654, packaging_stock_by_unit: { BOX: 12 }, total_warehouses: 4, active_warehouses: 4, low_stock_items: 99, out_of_stock_items: 98, recent_stock_movements: 7, tracked_finished_items: 1, tracked_packaging_items: 1 },
  warehouses: [], named_locations: [], stock_distribution: [], category_stock: [{ category: "Herbal Masala", quantity: 424242 }],
  low_stock: [], out_of_stock: [], recent_returns: [], recent_adjustments: [],
  recent_transfers: [{ id: "t1", reference_no: "TR-1", source: { code: "251" }, destination: { code: "402" }, total_quantity: 777, lines: [{ quantity: 700 }, { quantity: 77 }] }],
}

vi.mock("@/services/ims", () => ({
  useDashboard: (params: Record<string, unknown>) => {
    state.dashboardParams.push(params)
    return { data: dashboard, isLoading: false, isError: false, refetch: vi.fn() }
  },
  useWarehouses: () => ({ data: [], isLoading: false }),
}))
vi.mock("@/services/ims-analytics", () => ({
  useImsAnalytics: (params: Record<string, unknown>) => {
    state.analyticsParams.push(params)
    return {
      data: state.analytics ?? undefined, isError: Boolean(state.analyticsError), error: state.analyticsError,
      isFetching: false, refetch: vi.fn(),
    }
  },
}))

const card = (name: string) => screen.getByRole("group", { name })

describe("IMS analytics dashboard", () => {
  beforeEach(() => {
    state.analytics = analytics()
    state.analyticsError = null
    state.dashboardParams.length = 0
    state.analyticsParams.length = 0
  })

  it("renders every analytics section", () => {
    renderWithProviders(<ImsDashboardPage />)
    for (const title of [
      "Inventory movement", "Inventory balance trend", "Stock health", "Warehouse comparison",
      "Top 10 by available stock", "Top 10 fastest moving", "RTO analytics", "Stock adjustment analytics",
    ])
      expect(screen.getByRole("heading", { name: title })).toBeInTheDocument()
    for (const existing of ["Categories", "Warehouse overview", "Low-stock products", "Out-of-stock products", "Recent transfers", "Recent returns", "Recent adjustments"])
      expect(screen.getByText(existing)).toBeInTheDocument()
  })

  it("sends the same filters to the dashboard and the charts", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ImsDashboardPage />)
    await user.click(screen.getByRole("button", { name: "Last 7 days" }))
    const dash = state.dashboardParams.at(-1)!
    const chart = state.analyticsParams.at(-1)!
    for (const key of ["warehouse_id", "category", "q", "date_from", "date_to"]) expect(chart[key]).toEqual(dash[key])
    expect(chart.granularity).toBe("day")
    await user.click(screen.getByRole("button", { name: /^Jar/ }))
    expect(state.analyticsParams.at(-1)!.unit).toBe("finished:jar")
  })

  it("never shows totals that mix units", () => {
    renderWithProviders(<ImsDashboardPage />)
    const text = document.body.textContent ?? ""
    for (const mixed of ["987,654", "9,87,654", "424,242", "4,24,242", "777"]) expect(text).not.toContain(mixed)
    expect(screen.getByText("2 items")).toBeInTheDocument()
    expect(text).toContain("excluded from all quantities")
    expect(text).toContain("Mystery Drops")
  })

  it("uses product counts for stock health, with the unclassified ones named", () => {
    renderWithProviders(<ImsDashboardPage />)
    expect(screen.getByRole("img", { name: "Stock health: 6 healthy, 3 low stock, 1 out of stock" })).toBeInTheDocument()
    expect(screen.getByText(/2 with no stock ever recorded/)).toBeInTheDocument()
    expect(document.body.textContent).not.toContain("99")
  })

  it("shows unavailable states instead of zero, but keeps true zeros", () => {
    renderWithProviders(<ImsDashboardPage />)
    expect(card("RTO delivered")).toHaveTextContent("0 shipments")
    for (const name of ["Awaiting verification (IMS 402)", "Sellable restored to 402", "Damaged received"]) {
      expect(card(name)).toHaveTextContent("Unavailable")
      expect(card(name)).not.toHaveTextContent(/\b0\b/)
    }
    const automated = screen.getByRole("listitem", { name: "Automated shipment movements" })
    expect(automated).toHaveTextContent("Unavailable")
    expect(automated).not.toHaveTextContent("Added")
    expect(screen.getByText("Customer dispatches are not recorded in the IMS.")).toBeInTheDocument()
    expect(screen.getByText(/Outward is not recorded for this range/)).toBeInTheDocument()
    // The never-recorded Jar unit and warehouse 251.
    expect(screen.getAllByText("No record")).toHaveLength(2)
  })

  it("offers a table of the same numbers, with gaps marked", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ImsDashboardPage />)
    await user.click(screen.getByRole("button", { name: "Show data table for Inventory balance trend" }))
    const [, before, first] = within(screen.getByRole("table")).getAllByRole("row")
    expect(within(before).getAllByRole("cell").slice(1).map((c) => c.textContent)).toEqual(Array(4).fill("No record"))
    expect(within(first).getAllByRole("cell").slice(1).map((c) => c.textContent)).toEqual(
      ["No earlier record", "10", "Not recorded", "9"])
  })

  it("shows quantity charts as unavailable when no unit is approved", () => {
    const reason = "No approved stock unit."
    const off = { available: false, reason, rows: [] }
    state.analytics = analytics({
      units: [],
      balance: { available: false, reason, history_start: null, periods: [], totals: null, history: null },
      warehouses: off, top_stock: off, fastest_moving: off, adjustments: off,
    })
    renderWithProviders(<ImsDashboardPage />)
    expect(screen.getAllByText(reason).length).toBeGreaterThanOrEqual(6)
    expect(screen.queryByRole("button", { name: /Show data table/ })).not.toBeInTheDocument()
  })

  it("keeps the operational sections when charts fail to load", () => {
    state.analytics = null
    state.analyticsError = new Error("boom")
    renderWithProviders(<ImsDashboardPage />)
    expect(screen.getByRole("alert")).toHaveTextContent("Charts could not be loaded")
    expect(screen.getByText("Warehouse overview")).toBeInTheDocument()
    const healthy = screen.getByText("Healthy Products").closest("a")!
    expect(healthy).toHaveTextContent("—")
  })
})
