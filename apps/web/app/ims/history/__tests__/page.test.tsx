import { beforeEach, describe, expect, it, vi } from "vitest"
import { screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"

import ImsHistoryPage from "@/app/ims/history/page"
import { renderWithProviders } from "@/test-utils/render-with-providers"

const state = vi.hoisted(() => ({
  ledger: [] as Record<string, unknown>[],
  summary: [] as Record<string, unknown>[],
  items: [] as Record<string, unknown>[],
}))

const item = { id: "i1", kind: "finished", name: "Herbal Masala — Paan Flavour", product_key: "p1", sku: "AW-HM-PN-60", category: null, unit: null }
const w402 = { id: "w402", code: "402", name: "Office" }
const shipmentRow = (type: string, delta: number) => ({
  id: type, movement_type: type, warehouse: w402, item, quantity_delta: delta, quantity_before: 0, quantity_after: 0,
  reference_no: type === "shipment_out" ? "SHP-1" : "RTO-1", transfer_id: null, actor: "Local Verify",
  occurred_at: "2026-12-01T05:40:41+00:00", notes: null,
  shipment: {
    shipment_id: "s1", order_id: "o1", order_number: "TEST-ORD-005", awb: "TEST-AWB-0008",
    direction: delta < 0 ? "outward" : "inward", courier_status: delta < 0 ? "Out for Delivery" : "RTO Delivered",
    courier_event_at: null, source: "Shiprocket",
  },
})
const totals = { opening: 1000, inward: 1, outward: 1, transfer_in: 30, transfer_out: 30, closing: 1000 }
const ok = (data: unknown) => ({ isLoading: false, isError: false, error: null, data, refetch: vi.fn() })

vi.mock("@/lib/auth-context", () => ({ useAuth: () => ({ hasPermission: () => true }) }))

vi.mock("@/services/ims", () => ({
  useLedger: (params: Record<string, unknown>) => {
    state.ledger.push(params)
    return ok({ items: [shipmentRow("shipment_return_in", 1), shipmentRow("shipment_out", -1)], total_items: 2, page: 1, page_size: 25 })
  },
  useLedgerSummary: (params: Record<string, unknown>) => {
    state.summary.push(params)
    return ok({ date_from: "2026-12-01", date_to: "2026-12-01", all_warehouses: totals, warehouses: [{ warehouse: w402, ...totals }] })
  },
  useLedgerItemSummary: (params: Record<string, unknown>) => {
    state.items.push(params)
    return ok({ items: [{ item, ...totals }], total_items: 1, page: 1, page_size: 25 })
  },
  useTransfers: () => ok({ items: [], total_items: 0, page: 1, page_size: 10 }),
  useWarehouses: () => ({ data: [w402] }),
  useStockInward: () => ({ mutate: vi.fn(), isPending: false }),
  useAdjust: () => ({ mutate: vi.fn(), isPending: false }),
  useItemSearch: () => ({ data: [] }),
  useItemDetail: () => ({ data: null }),
  useCatalogVariantSearch: () => ({ data: [] }),
  resolveFinishedItem: vi.fn(),
  newIdempotencyKey: () => "k",
  downloadHistoryExport: vi.fn(),
}))

describe("Inventory History search", () => {
  beforeEach(() => {
    state.ledger.length = 0
    state.summary.length = 0
    state.items.length = 0
  })

  it("shows transfers on their own line, never inside Inward or Outward", () => {
    renderWithProviders(<ImsHistoryPage />)
    expect(screen.getAllByText("Transfers in +30").length).toBeGreaterThan(0)
    expect(screen.getAllByText("Transfers out −30").length).toBeGreaterThan(0)
  })

  it("offers search by product, SKU, order, AWB and reference", () => {
    renderWithProviders(<ImsHistoryPage />)
    expect(screen.getByRole("textbox", { name: "Search inventory history" })).toHaveAttribute(
      "placeholder", "Product, SKU, order, AWB or reference")
  })

  it("sends an AWB search to the movements and both summaries, keeping the other filters", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ImsHistoryPage />)
    await user.type(screen.getByLabelText("From date"), "2026-12-01")
    await user.type(screen.getByRole("textbox", { name: "Search inventory history" }), "TEST-AWB-0008")

    await waitFor(() => expect(state.ledger.at(-1)).toMatchObject({ q: "TEST-AWB-0008", date_from: "2026-12-01" }))
    expect(state.summary.at(-1)).toMatchObject({ q: "TEST-AWB-0008", date_from: "2026-12-01" })
    expect(state.items.at(-1)).toMatchObject({ q: "TEST-AWB-0008", date_from: "2026-12-01" })
  })

  it("shows both shipment movements for the searched AWB with order and AWB", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ImsHistoryPage />)
    await user.type(screen.getByRole("textbox", { name: "Search inventory history" }), "TEST-ORD-005")
    await user.click(screen.getByRole("tab", { name: "Detailed movements" }))

    const cells = screen.getAllByLabelText("Shipment details")
    expect(cells).toHaveLength(2)
    for (const cell of cells) {
      expect(cell).toHaveTextContent("Order TEST-ORD-005")
      expect(cell).toHaveTextContent("AWB TEST-AWB-0008")
    }
    const rows = screen.getAllByRole("row").slice(1)
    expect(within(rows[0]).getByText("+1")).toBeInTheDocument()
    expect(within(rows[1]).getByText("−1")).toBeInTheDocument()
  })
})
