import { beforeEach, describe, expect, it, vi } from "vitest"
import { screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"

import ImsDeliveredProductsPage from "@/app/ims/delivery-report/page"
import { istDateKey } from "@/lib/ist-date"
import { renderWithProviders } from "@/test-utils/render-with-providers"
import type { ConvertedSku, DeliveredProduct, DeliveredProductsReport, RtoProduct } from "@/types/ims-delivered-products"

const state = vi.hoisted(() => ({
  data: null as unknown,
  calls: [] as { range: Record<string, string>; enabled: boolean }[],
  download: vi.fn(),
  refetch: vi.fn(),
}))

vi.mock("@/services/ims-delivered-products", () => ({
  useDeliveredProducts: (range: Record<string, string>, enabled: boolean) => {
    state.calls.push({ range, enabled })
    return { isLoading: false, isError: false, isFetching: false, error: null, data: state.data, refetch: state.refetch }
  },
  downloadProductReport: state.download,
}))

const sold = (name: string, unit: string, skus: [string, number, number][] = []): DeliveredProduct => ({
  name,
  unit,
  quantity: skus.reduce((n, [, packs, per]) => n + packs * per, 0),
  skus: skus.map(([sku, packs, per]) => ({ sku, units_per_pack: per, packs, units: packs * per })),
})
const back = (name: string, over: Partial<RtoProduct> = {}): RtoProduct => ({
  key: name, name, approved_unit: null, units: [], awaiting_converted: [], awaiting_packs: [], has_unverified: false, ...over,
})

const made = (sku: string, quantity: number, per_pack: number, unit: string): ConvertedSku => ({
  sku, label: null, quantity, per_pack, unit, units: quantity * per_pack, basis: "Categories packaging label",
})

function report(): DeliveredProductsReport {
  return {
    filters: { date_from: "2026-12-01", date_to: "2026-12-01" },
    generated_at: "2026-12-01T12:00:00+05:30",
    refresh: { shiprocket_orders: "2026-12-01T17:05:29+05:30", shiprocket_tracking: "2026-12-01T17:40:00+05:30", shopify_orders: "2026-12-01T19:05:00+05:30", shopify_products: "2026-12-01T18:21:00+05:30", shopify_orders_stored: 23047 },
    coverage: { fetched: true, covers_range: true, needed_from: "2026-10-02" },
    unknown_skus: [{ sku: "KIT-9", name: "Mystery Kit", quantity: 3, rto_quantity: 1 }],
    delivered: {
      source: "Shopify",
      units: [{ unit: "Outer", quantity: 12 }, { unit: "Bottle", quantity: 5 }, { unit: "Jar", quantity: 0 }],
      orders: { delivered: 8, fulfillments: 8 },
      coverage: { fetched: true, covered_from: "2026-10-01", covered_until: "2026-12-01T20:00:00+05:30", covers_start: true, covers_end: true },
      refresh: { shopify_orders: "2026-12-01T20:05:00+05:30", shopify_orders_stored: 29249 },
      categories: [
        { category: "Herbal Masala", units: [{ unit: "Outer", quantity: 12 }], products: [
          sold("Paan Flavour", "Outer", [["AW-HM-PN-120", 5, 2], ["AW-HM-PN-60", 2, 1]]),
          sold("Gutka Flavour", "Outer"),
          sold("Royal Tobacco Flavour", "Outer"),
        ] },
        { category: "Ayurvedic Products", units: [{ unit: "Bottle", quantity: 5 }], products: [sold("Arjuna Plus Tablets", "Bottle", [["ARJ-PLS-30", 5, 1]])] },
        { category: "Nutraceutical Products", units: [{ unit: "Jar", quantity: 0 }], products: [sold("Sleep Gummies", "Jar")] },
      ],
      exceptions: {
        rows: [{ order_number: "AWL77", sku: "SHJT-VJR-1", product_name: "Mardshakti Kit", quantity: 2, reason: "Bundle or kit: not an IMS product" }],
        total: 1,
        reasons: [{ reason: "Bundle or kit: not an IMS product", rows: 1, quantity: 2 }],
      },
    },
    rto: {
      units: [{ unit: "Bottle", received: 9, sellable: 6, damaged: 3, missing: 1, awaiting: 2, unreconciled: 4 }],
      awaiting_packs: 40,
      categories: [
        { category: "Herbal Masala", products: [back("Paan Flavour", { awaiting_packs: [{ sku: "AW-HM-PN-60", label: "1 Outer", quantity: 40 }] }), back("Gutka Flavour"), back("Royal Tobacco Flavour")] },
        { category: "Ayurvedic Products", products: [back("Arjuna Plus Tablets", { units: [{ unit: "Bottle", sellable: 6, damaged: 3, missing: 1, awaiting: 2, unreconciled: 4 }], awaiting_converted: [made("ARJ-PLS-60", 1, 2, "Bottle")] })] },
      ],
      shipments: { parcels: 300, initiated: 15, in_transit: 201, delivered: 84, awaiting_receipt: 83, awaiting_unverified: 0, received: 1, received_unreconciled: 1, matched_to_order: 300, awb_confirmed_in_shopify: 299 },
      receipt_lines: 1, unsplit_returns: 0, exception_reasons: [],
      orders: [{ order_number: "AWL901", awb: "AWB-R1", status: "Physically received by staff", date: "2026-12-01", items: "ARJ-PLS-30 × 10", sellable: 6, damaged: 3, missing: 1, stock: "Awaiting stock reconciliation", note: "" }],
      orders_total: 300,
    },
  }
}

const today = istDateKey(new Date())
const lastCall = () => state.calls.at(-1)!
const delivered = () => screen.getByRole("button", { name: /Total Delivered Products/ })
const returned = () => screen.getByRole("button", { name: /Total RTO Products/ })

describe("Delivered & RTO Products", () => {
  beforeEach(() => {
    state.data = report()
    state.calls.length = 0
    state.download.mockReset()
    state.refetch.mockReset()
  })

  it("shows two cards side by side, each counting unit on its own", () => {
    renderWithProviders(<ImsDeliveredProductsPage />)
    expect(delivered().parentElement).toBe(returned().parentElement)
    expect(delivered()).toHaveTextContent("12 Outer")
    expect(delivered()).toHaveTextContent("5 Bottle")
    expect(delivered()).toHaveTextContent("0 Jar")
    expect(delivered()).not.toHaveTextContent("17")
    expect(delivered()).toHaveTextContent("From 8 delivered orders with a Delivered status in Shopify")
    expect(returned()).toHaveTextContent("9 Bottle")
    // Awaiting units are named as not received, never added to the received total.
    expect(returned()).toHaveTextContent("Awaiting receipt, not received: 2 Bottle")
    expect(returned()).toHaveTextContent("Plus 40 awaiting SKU packs with no approved counting unit")
    expect(returned()).toHaveTextContent("15 initiated · 201 in transit · 83 awaiting receipt · 1 received")
    expect(returned()).toHaveTextContent("1 received parcel awaiting stock reconciliation")
    expect(screen.queryByRole("region", { name: "Herbal Masala" })).not.toBeInTheDocument()
  })

  it("opens the delivered breakdown with every product, zeros included, without disclaimers", async () => {
    const user = userEvent.setup()
    const { container } = renderWithProviders(<ImsDeliveredProductsPage />)
    await user.click(delivered())

    const masala = screen.getByRole("region", { name: "Herbal Masala" })
    expect(masala).toHaveTextContent("3 products")
    expect(masala).toHaveTextContent("Paan Flavour12 Outer")
    expect(masala).toHaveTextContent("AW-HM-PN-120: 5 packs × 2 = 10 Outer")
    expect(masala).toHaveTextContent("AW-HM-PN-60: 2 packs × 1 = 2 Outer")
    expect(masala).toHaveTextContent("Gutka Flavour0 Outer")
    expect(masala).toHaveTextContent("Royal Tobacco Flavour0 Outer")
    expect(masala).toHaveTextContent("Herbal Masala total12 Outer")
    expect(screen.getByRole("region", { name: "Nutraceutical Products" })).toHaveTextContent("Sleep Gummies0 Jar")
    expect(screen.getByRole("region", { name: "Ayurvedic Products" })).toHaveTextContent("Arjuna Plus Tablets5 Bottle")
    expect(screen.queryByRole("region", { name: "Data exceptions" })).not.toBeInTheDocument()
    expect(container.textContent).not.toMatch(/Data exceptions|Delivered per Shopify|never added together/)
    expect(container.textContent).not.toMatch(/In Transit|Sellable|Awaiting receipt \(/)
    expect(screen.queryByRole("button", { name: /Delivered orders/ })).not.toBeInTheDocument()
  })

  it("opens the RTO breakdown with receipts and awaiting kept apart", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ImsDeliveredProductsPage />)
    await user.click(returned())

    const status = screen.getByLabelText("RTO parcel status")
    expect(status).toHaveTextContent("RTO Initiated15")
    expect(status).toHaveTextContent("RTO In Transit201")
    expect(status).toHaveTextContent("RTO Delivered, awaiting receipt83")
    expect(status).toHaveTextContent("Physically received1")
    const table = screen.getByRole("table", { name: "Ayurvedic Products returns" })
    for (const head of ["Sellable", "Damaged / unusable", "Missing", "Awaiting receipt", "Received or missing, stock not reconciled"])
      expect(within(table).getByRole("columnheader", { name: head })).toBeInTheDocument()
    expect(within(table).getAllByRole("row")[1]).toHaveTextContent("Arjuna Plus TabletsBottle63124")
    expect(table).toHaveTextContent("ARJ-PLS-60: 1 pack × 2 = 2 Bottle")
    const masala = screen.getByRole("table", { name: "Herbal Masala returns" })
    expect(within(masala).getAllByRole("row")).toHaveLength(4) // header and every product
    expect(masala).toHaveTextContent("AW-HM-PN-60 (1 Outer): 40 packs")
    expect(screen.getByRole("region", { name: "Ayurvedic Products" })).toHaveTextContent("9 Bottle received")

    await user.click(screen.getByRole("button", { name: /RTO orders/ }))
    expect(screen.getByRole("table", { name: "RTO orders" })).toHaveTextContent("6 sellable · 3 damaged · 1 missing")
    expect(screen.getByRole("table", { name: "RTO orders" })).toHaveTextContent("Awaiting stock reconciliation")
    expect(screen.queryByText("AWB-D1")).not.toBeInTheDocument()
    // Opening one report closes the other.
    await user.click(delivered())
    expect(screen.queryByLabelText("RTO parcel status")).not.toBeInTheDocument()
  })

  it("filters by date, exports each report and reloads", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ImsDeliveredProductsPage />)
    const month = `${today.slice(0, 7)}-01`
    expect(state.calls[0]).toEqual({ range: { date_from: month, date_to: today }, enabled: true })
    await user.click(screen.getByRole("button", { name: "Today" }))
    expect(lastCall().range).toEqual({ date_from: today, date_to: today })
    await user.click(screen.getByRole("button", { name: "Last month" }))
    expect(lastCall().range.date_to < month).toBe(true)
    await user.click(screen.getByRole("button", { name: "This month" }))
    await user.clear(screen.getByLabelText("From date"))
    await user.type(screen.getByLabelText("From date"), "2025-01-15")
    const range = { date_from: "2025-01-15", date_to: today }
    await user.click(screen.getByRole("button", { name: /delivered excel/i }))
    expect(state.download).toHaveBeenLastCalledWith("delivered", range)
    await user.click(screen.getByRole("button", { name: /rto excel/i }))
    expect(state.download).toHaveBeenLastCalledWith("rto", range)
    await user.click(screen.getByRole("button", { name: /reload report/i }))
    expect(state.refetch).toHaveBeenCalled()
  })

  it("shows no fetch or coverage messages", () => {
    const data = report()
    data.delivered.coverage = { fetched: false, covered_from: null, covered_until: null, covers_start: false, covers_end: false }
    state.data = data
    const { container } = renderWithProviders(<ImsDeliveredProductsPage />)
    expect(container.textContent).not.toMatch(/fetched|Last refreshed|Shiprocket data does not/)
  })

  it("lists SKUs outside the product totals with their packs, and says nothing when there are none", () => {
    const clean = report()
    clean.unknown_skus = []
    state.data = clean
    const { container, unmount } = renderWithProviders(<ImsDeliveredProductsPage />)
    expect(screen.queryByRole("region", { name: "Other SKUs" })).not.toBeInTheDocument()
    expect(container.textContent).not.toContain("Other SKUs")
    unmount()

    const data = report()
    data.delivered.other_skus = [
      { sku: "OLD-1", name: "Old product", quantity: 7, orders: 2, status: "inactive" },
      { sku: "MAN-1", name: "Manual one", quantity: 3, orders: 1, status: "registered_no_conversion" },
      { sku: "ODD-1", name: "Odd", quantity: 2, orders: 1, status: "unregistered" },
    ]
    data.inactive_skus = [{ sku: "OLD-1", packs: 4 }]
    state.data = data
    renderWithProviders(<ImsDeliveredProductsPage />)
    const table = screen.getByRole("table", { name: "Other SKUs" })
    expect(table).toHaveTextContent("OLD-1")
    expect(table).toHaveTextContent("Deactivated: not in totals")
    expect(table).toHaveTextContent("Registered, no unit conversion")
    expect(table).toHaveTextContent("Not registered")
    expect(table).toHaveTextContent("RTO / awaiting return") // the deactivated RTO lines and the unknown KIT-9
    expect(screen.getByRole("link", { name: "Manage SKUs" })).toHaveAttribute("href", "/ims/skus")
  })

  it("refuses a range that ends before it starts", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ImsDeliveredProductsPage />)
    await user.clear(screen.getByLabelText("To date"))
    await user.type(screen.getByLabelText("To date"), "2000-01-01")
    expect(screen.getByRole("alert")).toHaveTextContent("not after the To date")
    expect(screen.getByRole("button", { name: /delivered excel/i })).toBeDisabled()
    expect(screen.getByRole("button", { name: /rto excel/i })).toBeDisabled()
    expect(lastCall().enabled).toBe(false)
  })
})
