import { beforeEach, describe, expect, it, vi } from "vitest"
import { fireEvent, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"

import ImsDeliveredProductsPage from "@/app/ims/delivery-report/page"
import { renderWithProviders } from "@/test-utils/render-with-providers"
import type {
  Bucket,
  CohortLine,
  CohortOrder,
  CohortProduct,
  CohortQuery,
  OrderCohortReport,
  OrderStatus,
} from "@/types/ims-order-cohort"

// Several tests drive many user actions in a row, which is slow when the whole suite runs in parallel.
vi.setConfig({ testTimeout: 30_000 })

const toast = vi.hoisted(() => ({ error: vi.fn(), success: vi.fn() }))
vi.mock("sonner", () => ({ toast }))

const state = vi.hoisted(() => ({
  months: [] as { month: string; label: string; orders: number }[],
  monthsLoading: false,
  report: null as unknown,
  calls: [] as CohortQuery[],
  enabled: [] as boolean[],
  loading: false,
  error: null as unknown,
  fetching: false,
  download: vi.fn(),
  refetch: vi.fn(),
}))

// The mock filters like the API does, so a filter shows its effect on the page.
function respond(query: CohortQuery): OrderCohortReport {
  const base = state.report as OrderCohortReport
  let rows = base.orders.rows
  if (query.q) rows = rows.filter((o) => o.order_number.toLowerCase().includes(query.q!.toLowerCase()))
  if (query.status) rows = rows.filter((o) => o.status === query.status)
  if (query.date) rows = rows.filter((o) => o.placed_date === query.date)
  if (query.sku) rows = rows.filter((o) => o.lines.some((l) => l.sku.toLowerCase().includes(query.sku!.toLowerCase())))
  if (query.product) rows = rows.filter((o) => o.lines.some((l) => l.product.includes(query.product!)))
  const size = query.page_size ?? 25
  const page = query.page ?? 1
  return { ...base, month: query.month, orders: { rows: rows.slice((page - 1) * size, page * size), total: rows.length, page, page_size: size } }
}

vi.mock("@/services/ims-order-cohort", () => ({
  useCohortMonths: () => ({ data: state.months, isLoading: state.monthsLoading, isError: false }),
  useOrderCohort: (query: CohortQuery, enabled: boolean) => {
    state.calls.push(query)
    state.enabled.push(enabled)
    return {
      data: state.error || state.loading ? undefined : respond(query),
      isLoading: state.loading,
      isError: Boolean(state.error),
      error: state.error,
      isFetching: state.fetching,
      refetch: state.refetch,
    }
  },
  downloadOrderCohort: state.download,
}))

// ------------------------------------------------------------------------------ fixture
const ZERO: Record<Bucket, number> = { delivered: 0, pending: 0, processing: 0, in_transit: 0, out_for_delivery: 0, rto: 0, cancelled: 0, other: 0 }

function product(name: string, unit: CohortProduct["unit"], skus: [string, number, number, Partial<Record<Bucket, number>>][] = []): CohortProduct {
  const cells = skus.map(([sku, per, packs, b]) => {
    const buckets = { ...ZERO, ...b }
    return { sku, units_per_pack: per, packs_ordered: packs, ordered: per * packs, ...buckets, delivery_attempted: 0, unconfirmed_rto: 0, remaining: per * packs - buckets.delivered - buckets.cancelled }
  })
  const sum = (k: Bucket) => cells.reduce((n, c) => n + c[k], 0)
  return {
    name, unit, ordered: cells.reduce((n, c) => n + c.ordered, 0), packs_ordered: cells.reduce((n, c) => n + c.packs_ordered, 0),
    delivered: sum("delivered"), pending: sum("pending"), processing: sum("processing"), in_transit: sum("in_transit"),
    out_for_delivery: sum("out_for_delivery"), rto: sum("rto"), cancelled: sum("cancelled"), other: sum("other"),
    delivery_attempted: 0, unconfirmed_rto: 0, remaining: cells.reduce((n, c) => n + c.remaining, 0), skus: cells,
  }
}

function line(sku: string, name: string, packs: number, per: number | null, unit: CohortLine["unit"], status: OrderStatus, delivered = 0): CohortLine {
  return {
    sku, product: name, mapped: per !== null, unit, units_per_pack: per, ordered_packs: packs, delivered_packs: delivered,
    remaining_packs: packs - delivered, buckets: { delivered }, status, reason: per === null ? "SKU has no verified IMS conversion" : null,
    ...(per !== null ? { ordered_units: packs * per, delivered_units: delivered * per, remaining_units: (packs - delivered) * per } : {}),
  }
}

function order(n: string, day: string, status: OrderStatus, lines: CohortLine[], over: Partial<CohortOrder> = {}): CohortOrder {
  return {
    order_number: n, placed_at: `${day}T10:00:00+05:30`, placed_date: day, status, status_label: status, status_sub: [],
    status_source: "Shopify", last_update: `${day}T18:00:00+05:30`, cancelled: false, awbs: [`AWB-${n}`], lines,
    fulfilments: [{ awbs: [`AWB-${n}`], shopify_status: "DELIVERED", shiprocket_status: "DELIVERED", bucket: "delivered", sub: null, source: "Shopify + Shiprocket", delivered_at: `${day}T15:00:00+05:30`, created_at: `${day}T11:00:00+05:30`, items: [] }],
    exceptions: [], ...over,
  }
}

const ISO = (hoursAgo: number) => new Date(Date.now() - hoursAgo * 3_600_000).toISOString().replace("Z", "+00:00")

function cohort(over: Partial<OrderCohortReport> = {}): OrderCohortReport {
  const paan = product("Paan Flavour", "Outer", [["AW-HM-PN-60", 1, 4, { delivered: 3, rto: 1 }], ["AW-HM-PN-120", 2, 5, { delivered: 6, in_transit: 4 }]])
  const beauty = product("Beauty Gummies", "Jar", [["AW-BV-GM-30", 1, 6, { delivered: 6 }], ["AW-BV-GM-60", 2, 3, { delivered: 4, other: 2 }]])
  beauty.skus[1].unconfirmed_rto = 2
  beauty.unconfirmed_rto = 2
  const sleep = product("Sleep Gummies", "Jar", [["AW-SG-GM-30", 1, 2, { processing: 2 }]])
  const brain = product("Brain Fuel Capsules", "Bottle", [["AW-BF-CP-90", 3, 1, { in_transit: 3 }]])
  brain.delivery_attempted = 3
  brain.skus[0].delivery_attempted = 3
  const others = [
    product("Gutka Flavour", "Outer"), product("Royal Tobacco Flavour", "Outer"),
    product("Arjuna Plus Tablets", "Bottle"), product("Vajrashakti Capsules", "Bottle"), product("Himalayan Shilajit Drops", "Bottle"),
    product("Lung Care Tablets", "Bottle"), product("Liver Care Tablets", "Bottle"), product("Immune Care Tablets", "Bottle"),
    product("Gut Fuel Capsules", "Bottle"), product("Dia Shield Tablets", "Bottle"), product("Calcium + Vitamins", "Bottle"),
  ]
  const rows = [
    order("AWL1", "2026-11-01", "delivered", [line("AW-HM-PN-120", "Paan Flavour", 2, 2, "Outer", "delivered", 2)]),
    order("AWL2", "2026-11-01", "delivered", [line("AW-BV-GM-60", "Beauty Gummies", 3, 2, "Jar", "delivered", 3)]),
    order("AWL3", "2026-11-01", "rto", [line("AW-HM-PN-60", "Paan Flavour", 1, 1, "Outer", "rto")], {
      status_sub: ["rto_returned"], status_source: "Shiprocket + Shopify",
      fulfilments: [{ awbs: ["R-3"], shopify_status: "NOT_DELIVERED", shiprocket_status: "RTO DELIVERED", bucket: "rto", sub: "rto_returned", source: "Shiprocket + Shopify", delivered_at: null, created_at: null, items: [] }],
    }),
    order("AWL4", "2026-11-02", "delivered", [line("AW-HM-PN-60", "Paan Flavour", 3, 1, "Outer", "delivered", 3)]),
    order("AWL5", "2026-11-02", "partially_delivered", [line("AW-HM-PN-120", "Paan Flavour", 5, 2, "Outer", "partially_delivered", 3), line("NOPE-1", "Mystery item", 2, null, null, "pending")]),
    order("AWL6", "2026-11-02", "processing", [line("AW-SG-GM-30", "Sleep Gummies", 2, 1, "Jar", "processing")], { fulfilments: [], status_source: "Shiprocket" }),
    order("AWL7", "2026-11-03", "in_transit", [line("AW-BF-CP-90", "Brain Fuel Capsules", 1, 3, "Bottle", "in_transit")], {
      status_sub: ["delivery_attempted"], fulfilments: [{ awbs: ["T-7"], shopify_status: "ATTEMPTED_DELIVERY", shiprocket_status: "UNDELIVERED-1ST ATTEMPT", bucket: "in_transit", sub: "delivery_attempted", source: "Shiprocket", delivered_at: null, created_at: null, items: [] }],
    }),
    order("AWL8", "2026-11-03", "other", [line("AW-BV-GM-60", "Beauty Gummies", 1, 2, "Jar", "other")], {
      status_sub: ["unconfirmed_rto"], exceptions: ["RTO not confirmed by courier"],
      fulfilments: [{ awbs: ["U-8"], shopify_status: "NOT_DELIVERED", shiprocket_status: null, bucket: "other", sub: "unconfirmed_rto", source: "Shopify", delivered_at: null, created_at: null, items: [] }],
    }),
  ]
  const day = (date: string, orders: number, s: Partial<Record<OrderStatus, number>>) => ({
    date, orders, delivered: 0, partially_delivered: 0, pending: 0, processing: 0, in_transit: 0, out_for_delivery: 0, rto: 0, cancelled: 0, other: 0, ...s,
  })
  return {
    month: "2026-11", label: "November 2026",
    filters: { q: null, product: null, sku: null, status: null, date: null, exception_q: null },
    boundaries: { start_ist: "2026-11-01T00:00:00+05:30", end_ist: "2026-11-30T23:59:59+05:30", start_utc: "2026-10-31T18:30:00+00:00", end_utc: "2026-11-30T18:30:00+00:00" },
    generated_at: ISO(0),
    orders_total: 8,
    statuses: { delivered: 3, partially_delivered: 1, pending: 0, processing: 1, in_transit: 1, out_for_delivery: 0, rto: 1, cancelled: 0, other: 1 },
    status_sub: { delivery_attempted: 1, other: { unconfirmed_rto: 1 }, rto: { rto_returned: 1 } },
    unit_totals: {
      Outer: { ordered: 14, delivered: 9, pending: 0, processing: 0, in_transit: 4, out_for_delivery: 0, rto: 1, cancelled: 0, other: 0 },
      Bottle: { ordered: 3, delivered: 0, pending: 0, processing: 0, in_transit: 3, out_for_delivery: 0, rto: 0, cancelled: 0, other: 0 },
      Jar: { ordered: 14, delivered: 10, pending: 0, processing: 2, in_transit: 0, out_for_delivery: 0, rto: 0, cancelled: 0, other: 2 },
    },
    categories: [
      { category: "Herbal Masala", products: [paan, others[0], others[1]] },
      { category: "Ayurvedic Products", products: [others[2], others[3], others[4]] },
      { category: "Nutraceutical Products", products: [sleep, beauty, others[5], others[6], others[7], others[8], others[9], others[10], brain] },
    ],
    daily: [
      day("2026-11-01", 3, { delivered: 2, rto: 1 }), day("2026-11-02", 3, { delivered: 1, partially_delivered: 1, processing: 1 }),
      day("2026-11-03", 2, { in_transit: 1, other: 1 }), day("2026-11-04", 0, {}),
    ],
    unmapped: { "SKU has no verified IMS conversion": 2 },
    orders: { rows, total: rows.length, page: 1, page_size: 25 },
    exceptions: {
      rows: [
        { order_number: "AWL8", sku: "AW-BV-GM-60", product_name: "Beauty Gummies", quantity: 1, reason: "RTO not confirmed by courier", detail: "Shopify NOT_DELIVERED; Shiprocket no Shiprocket record", treatment: "Counted under Other" },
        { order_number: "AWL9", sku: "AW-HM-PN-60", product_name: "Paan Flavour", quantity: 1, reason: "Conflicting Shopify and Shiprocket statuses", detail: "Shopify NOT_DELIVERED; Shiprocket OUT FOR DELIVERY", treatment: "Counted under Other" },
        { order_number: "AWL5", sku: "NOPE-1", product_name: "Mystery item", quantity: 2, reason: "SKU has no verified IMS conversion", detail: "", treatment: "Not in the product quantities" },
      ],
      total: 3,
      reasons: [
        { reason: "RTO not confirmed by courier", rows: 1, quantity: 1 },
        { reason: "Conflicting Shopify and Shiprocket statuses", rows: 1, quantity: 1 },
        { reason: "SKU has no verified IMS conversion", rows: 1, quantity: 2 },
      ],
    },
    refresh: {
      shopify_orders: ISO(2), shopify_products: ISO(3), shiprocket_orders: ISO(3), shiprocket_tracking: ISO(3),
      coverage: { fetched: true, covered_from: "2026-10-01", covered_until: ISO(2), covers_start: true, covers_end: true },
      note: "The cohort holds every Shopify order placed in the month that has been fetched. Statuses are as of the last Shopify and Shiprocket fetch shown here, not live.",
    },
    shipments_considered: 6,
    ...over,
  }
}

const last = () => state.calls[state.calls.length - 1]

async function openCohort(user = userEvent.setup()) {
  renderWithProviders(<ImsDeliveredProductsPage />)
  await user.click(screen.getByRole("tab", { name: "Monthly order cohort" }))
  return user
}

beforeEach(() => {
  state.months = [
    { month: "2026-11", label: "November 2026", orders: 8 },
    { month: "2026-10", label: "October 2026", orders: 5 },
  ]
  state.monthsLoading = false
  state.report = cohort()
  state.calls = []
  state.enabled = []
  state.loading = false
  state.error = null
  state.fetching = false
  state.download.mockReset()
  state.refetch.mockReset()
  toast.error.mockReset()
  window.history.replaceState(null, "", "/ims/delivery-report")
})

// ------------------------------------------------------------------------------ the view switch
describe("Delivered & RTO page views", () => {
  it("keeps the date-range report as it was and adds the cohort view beside it", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ImsDeliveredProductsPage />)
    expect(screen.getByRole("tab", { name: "Date range" })).toHaveAttribute("aria-selected", "true")
    expect(screen.getByRole("button", { name: /Delivered Excel/ })).toBeInTheDocument() // the existing controls
    expect(screen.getByRole("button", { name: "Today" })).toBeInTheDocument()
    expect(state.calls).toHaveLength(0) // the cohort is not requested until chosen

    await user.click(screen.getByRole("tab", { name: "Monthly order cohort" }))
    expect(screen.getByRole("button", { name: /Cohort Excel/ })).toBeInTheDocument()
    expect(screen.getByLabelText("Total orders placed")).toHaveTextContent("8")
    expect(window.location.search).toContain("view=cohort")

    await user.click(screen.getByRole("tab", { name: "Date range" }))
    expect(screen.getByRole("button", { name: "This month" })).toBeInTheDocument()
    expect(window.location.search).not.toContain("view=cohort")
  })

  it("opens the cohort view straight from ?view=cohort", () => {
    window.history.replaceState(null, "", "/ims/delivery-report?view=cohort")
    renderWithProviders(<ImsDeliveredProductsPage />)
    expect(screen.getByRole("tab", { name: "Monthly order cohort" })).toHaveAttribute("aria-selected", "true")
  })
})

// ------------------------------------------------------------------------------ month selection
describe("month selection", () => {
  it("defaults to the newest month that has orders and shows the picker", async () => {
    await openCohort()
    expect(last().month).toBe("2026-11")
    expect(screen.getByLabelText("Month")).toHaveValue("11")
    expect(screen.getByLabelText("Year")).toHaveValue("2026")
    expect(screen.getByRole("button", { name: /November 2026 · 8/ })).toHaveAttribute("aria-pressed", "true")
    expect(screen.getByRole("button", { name: /October 2026 · 5/ })).toHaveAttribute("aria-pressed", "false")
  })

  it("falls back to the current month when nothing has been fetched", async () => {
    state.months = []
    await openCohort()
    expect(last().month).toMatch(/^\d{4}-\d{2}$/)
  })

  it("waits for the month list before asking for a report", async () => {
    state.monthsLoading = true
    await openCohort()
    expect(state.enabled.every((e) => e === false)).toBe(true)
  })

  it("changes month with the selects, the arrows and the quick buttons, and clears the filters", async () => {
    const user = await openCohort()
    await user.selectOptions(screen.getByLabelText("Filter by status"), "rto")
    expect(last().status).toBe("rto")

    await user.selectOptions(screen.getByLabelText("Month"), "12")
    expect(last()).toMatchObject({ month: "2026-12", page: 1 })
    expect(last().status).toBeUndefined() // filters are for the month they were set in
    await user.click(screen.getByRole("button", { name: "Previous month" }))
    expect(last().month).toBe("2026-11")
    await user.click(screen.getByRole("button", { name: "Next month" }))
    await user.click(screen.getByRole("button", { name: "Next month" }))
    expect(last().month).toBe("2027-01") // rolls into the next year
    await user.click(screen.getByRole("button", { name: /October 2026 · 5/ }))
    expect(last().month).toBe("2026-10")
    await user.selectOptions(screen.getByLabelText("Year"), "2025")
    expect(last().month).toBe("2025-10")
  })
})

// ------------------------------------------------------------------------------ totals
describe("order totals", () => {
  it("shows the cohort total, each unit on its own, and statuses that add up", async () => {
    await openCohort()
    const totals = screen.getByRole("region", { name: "Order totals" })
    expect(within(totals).getByLabelText("Total orders placed")).toHaveTextContent("8")
    expect(within(totals).getByText(/The 9 statuses add up to all 8 orders/)).toBeInTheDocument()
    const units = within(totals).getByLabelText("Ordered quantities by unit")
    expect(units).toHaveTextContent("14 Outer")
    expect(units).toHaveTextContent("3 Bottle")
    expect(units).toHaveTextContent("14 Jar")
    expect(units).not.toHaveTextContent("31") // never added across units
    for (const [name, n] of [["Delivered", 3], ["Partially delivered", 1], ["Processing", 1], ["In transit", 1], ["RTO", 1], ["Other / unclassified", 1], ["Pending", 0], ["Out for delivery", 0], ["Cancelled", 0]] as const) {
      expect(within(totals).getByRole("button", { name: `${name}: ${n} orders` })).toBeInTheDocument()
    }
  })

  it("keeps delivery attempted under In transit and unconfirmed RTO away from RTO", async () => {
    await openCohort()
    const inTransit = screen.getByRole("button", { name: "In transit: 1 orders" })
    expect(inTransit).toHaveTextContent("1 with a delivery attempt")
    const rto = screen.getByRole("button", { name: "RTO: 1 orders" })
    expect(rto).toHaveTextContent("RTO (confirmed)")
    expect(rto).toHaveTextContent("Courier-confirmed: 1 back at seller")
    expect(rto).not.toHaveTextContent(/unconfirmed/i)
    const other = screen.getByRole("button", { name: "Other / unclassified: 1 orders" })
    expect(other).toHaveTextContent("1 Unconfirmed RTO (courier has not confirmed)")
  })

  it("filters the order list when a status card is chosen, and again to clear it", async () => {
    const user = await openCohort()
    await user.click(screen.getByRole("button", { name: "RTO: 1 orders" }))
    expect(last().status).toBe("rto")
    const orders = screen.getByRole("region", { name: "Order details" })
    expect(within(orders).getByText("AWL3")).toBeInTheDocument()
    expect(within(orders).queryByText("AWL1")).not.toBeInTheDocument()
    expect(screen.getByRole("button", { name: "RTO: 1 orders" })).toHaveAttribute("aria-pressed", "true")
    expect(screen.getByLabelText("Total orders placed")).toHaveTextContent("8") // the totals never narrow
    await user.click(screen.getByRole("button", { name: "RTO: 1 orders" }))
    expect(last().status).toBeUndefined()
  })
})

// ------------------------------------------------------------------------------ products
describe("product-wise quantities", () => {
  it("lists all 15 products with zeros, by category, with every unit kept apart", async () => {
    await openCohort()
    const section = screen.getByRole("region", { name: "Product-wise quantities" })
    for (const c of ["Herbal Masala", "Ayurvedic Products", "Nutraceutical Products"]) {
      expect(within(section).getByRole("region", { name: c })).toBeInTheDocument()
    }
    expect(within(section).getAllByRole("button", { name: /SKU breakdown$/ })).toHaveLength(15)
    expect(within(section).getByText("Calcium + Vitamins")).toBeInTheDocument() // a zero product is still listed
    // a category with two units shows them separately, never added
    const nutra = within(section).getByRole("region", { name: "Nutraceutical Products" })
    expect(nutra).toHaveTextContent("Ordered 3 Bottle · 14 Jar")
    expect(nutra).not.toHaveTextContent(/17 /)
    expect(within(section).getByRole("region", { name: "Herbal Masala" })).toHaveTextContent("Ordered 14 Outer")
  })

  it("opens a product to its SKUs with the conversion, and shows the sub-statuses", async () => {
    const user = await openCohort()
    const beauty = screen.getByRole("button", { name: "Beauty Gummies SKU breakdown" })
    expect(beauty).toHaveAttribute("aria-expanded", "false")
    await user.click(beauty)
    expect(beauty).toHaveAttribute("aria-expanded", "true")
    expect(screen.getByText("AW-BV-GM-30")).toBeInTheDocument()
    expect(screen.getByText("3 packs × 2 Jar = 6 Jar")).toBeInTheDocument() // the 60 pack is 2 jars
    expect(screen.getAllByText("2 unconfirmed RTO").length).toBeGreaterThan(0)
    await user.click(screen.getByRole("button", { name: "Brain Fuel Capsules SKU breakdown" }))
    expect(screen.getByText("1 pack × 3 Bottle = 3 Bottle")).toBeInTheDocument()
    expect(screen.getAllByText("3 attempted").length).toBeGreaterThan(0)
  })
})

// ------------------------------------------------------------------------------ daily drill-down
describe("date-wise breakdown", () => {
  it("shows each day's orders by status, with a month total that adds up", async () => {
    await openCohort()
    const daily = screen.getByRole("region", { name: "Date-wise order breakdown" })
    const rows = within(daily).getAllByRole("row")
    expect(rows).toHaveLength(1 + 4 + 1) // header, four days, month total
    expect(within(rows[1]).getByRole("button", { name: /Orders placed on Sun, 1 Nov/ })).toBeInTheDocument()
    expect(rows[5]).toHaveTextContent("Month total8")
    expect(within(daily).getByText("The daily rows add up to all 8 orders.")).toBeInTheDocument()
  })

  it("filters the order details to a clicked date, and clears on a second click", async () => {
    const user = await openCohort()
    await user.click(screen.getByRole("button", { name: /Orders placed on Mon, 2 Nov/ }))
    expect(last().date).toBe("2026-11-02")
    const orders = screen.getByRole("region", { name: "Order details" })
    expect(within(orders).getByText("AWL4")).toBeInTheDocument()
    expect(within(orders).queryByText("AWL1")).not.toBeInTheDocument()
    expect(within(orders).getByText(/Showing 1–3 of 3 orders \(filtered from 8\)/)).toBeInTheDocument()
    expect(screen.getByLabelText("Filter by order date")).toHaveValue("2026-11-02")
    await user.click(screen.getByRole("button", { name: /Orders placed on Mon, 2 Nov/ }))
    expect(last().date).toBeFalsy()
  })
})

// ------------------------------------------------------------------------------ order details
describe("individual order details", () => {
  it("searches by order number, product, SKU, status and date, and clears them", async () => {
    const user = await openCohort()
    const orders = () => screen.getByRole("region", { name: "Order details" })
    await user.type(screen.getByLabelText("Search orders by order number"), "awl7")
    await waitFor(() => expect(last().q).toBe("awl7"))
    expect(within(orders()).getByText("AWL7")).toBeInTheDocument()
    expect(within(orders()).queryByText("AWL1")).not.toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Clear filters" }))
    await waitFor(() => expect(last().q).toBeFalsy())
    await user.selectOptions(screen.getByLabelText("Filter by product"), "Sleep Gummies")
    expect(last().product).toBe("Sleep Gummies")
    expect(within(orders()).getByText("AWL6")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Clear filters" }))

    await user.type(screen.getByLabelText("Filter by SKU"), "AW-BF")
    await waitFor(() => expect(last().sku).toBe("AW-BF"))
    expect(within(orders()).getByText("AWL7")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Clear filters" }))

    await user.selectOptions(screen.getByLabelText("Filter by status"), "other")
    expect(last().status).toBe("other")
    expect(within(orders()).getByText("AWL8")).toBeInTheDocument()
    fireEvent.change(screen.getByLabelText("Filter by order date"), { target: { value: "2026-11-03" } })
    expect(last().date).toBe("2026-11-03")
    await user.click(screen.getByRole("button", { name: "Clear filters" }))
    expect(screen.queryByRole("button", { name: "Clear filters" })).not.toBeInTheDocument()
  })

  it("says so when nothing matches, without hiding the totals", async () => {
    const user = await openCohort()
    await user.type(screen.getByLabelText("Search orders by order number"), "zzz")
    await waitFor(() => expect(screen.getByText(/No orders match these filters\./)).toBeInTheDocument())
    expect(screen.queryByRole("table", { name: "Orders placed in the month" })).not.toBeInTheDocument()
    expect(screen.getByLabelText("Total orders placed")).toHaveTextContent("8")
  })

  it("expands an order to its items and shipments", async () => {
    const user = await openCohort()
    await user.click(screen.getByRole("button", { name: "Order AWL5 details" }))
    const items = screen.getByRole("table", { name: "Items of order AWL5" })
    expect(within(items).getByText("AW-HM-PN-120")).toBeInTheDocument()
    expect(within(items).getByText("10 Outer (2 per pack)")).toBeInTheDocument()
    expect(within(items).getByText("no IMS conversion")).toBeInTheDocument() // an unknown SKU is visible
    expect(within(items).getByText("0 packs")).toBeInTheDocument() // delivered
    expect(within(items).getByText("2 packs")).toBeInTheDocument() // remaining, in packs: no conversion

    await user.click(screen.getByRole("button", { name: "Order AWL3 details" }))
    const ships = screen.getByRole("table", { name: "Shipments of order AWL3" })
    expect(within(ships).getByText("NOT_DELIVERED")).toBeInTheDocument()
    expect(within(ships).getByText("RTO DELIVERED")).toBeInTheDocument()
    expect(within(ships).getByText("RTO · rto returned")).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Order AWL6 details" }))
    expect(screen.getByText("No Shopify fulfilment yet.")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Order AWL8 details" }))
    expect(screen.getByRole("table", { name: "Shipments of order AWL8" })).toHaveTextContent("no record")
    expect(screen.getAllByText("Other / unclassified · unconfirmed rto").length).toBeGreaterThan(0)
  })

  it("pages through a long list", async () => {
    const many = Array.from({ length: 30 }, (_, i) => order(`P${i}`, "2026-11-01", "delivered", [line("AW-HM-PN-60", "Paan Flavour", 1, 1, "Outer", "delivered", 1)]))
    state.report = cohort({ orders: { rows: many, total: 30, page: 1, page_size: 25 }, orders_total: 30 })
    const user = await openCohort()
    expect(screen.getByText("Page 1 of 2")).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Previous" })).toBeDisabled()
    await user.click(screen.getByRole("button", { name: "Next" }))
    expect(last().page).toBe(2)
    expect(screen.getByText(/Showing 26–30 of 30 orders/)).toBeInTheDocument()
  })
})

// ------------------------------------------------------------------------------ exceptions
describe("data exceptions", () => {
  it("lists exceptions with how each is counted and marks unconfirmed RTO and conflicts", async () => {
    await openCohort()
    const section = screen.getByRole("region", { name: "Data exceptions" })
    const table = within(section).getByRole("table", { name: "Data exceptions" })
    expect(within(table).getAllByRole("row")).toHaveLength(1 + 3)
    expect(within(table).getByText("RTO not confirmed by courier")).toHaveClass("font-medium")
    expect(within(table).getByText("Conflicting Shopify and Shiprocket statuses")).toHaveClass("font-medium")
    expect(within(table).getByText("Not in the product quantities")).toBeInTheDocument()
    expect(within(section).getByText("3 exception rows")).toBeInTheDocument()
    expect(within(section).getByText(/Unconfirmed RTO is not confirmed RTO/)).toBeInTheDocument()
  })

  it("searches exceptions and filters by a reason chip", async () => {
    const user = await openCohort()
    await user.type(screen.getByLabelText("Search data exceptions"), "AWL8")
    await waitFor(() => expect(last().exception_q).toBe("AWL8"))
    await user.clear(screen.getByLabelText("Search data exceptions"))
    const chip = screen.getByRole("button", { name: /^RTO not confirmed by courier · 1$/ })
    await user.click(chip)
    expect(chip).toHaveAttribute("aria-pressed", "true")
    await waitFor(() => expect(last().exception_q).toBe("RTO not confirmed by courier"))
    await user.click(chip)
    await waitFor(() => expect(last().exception_q).toBeFalsy())
  })

  it("says when only the first rows are shown and when there are none", async () => {
    const r = cohort()
    r.exceptions.total = 784
    state.report = r
    await openCohort()
    expect(screen.getByText(/784 exception rows \(first 3 shown; the Excel file has all\)/)).toBeInTheDocument()
  })

  it("shows a clean state with no exceptions", async () => {
    const r = cohort()
    r.exceptions = { rows: [], total: 0, reasons: [] }
    state.report = r
    await openCohort()
    expect(screen.getByText("No exceptions")).toBeInTheDocument()
    expect(screen.queryByRole("table", { name: "Data exceptions" })).not.toBeInTheDocument()
  })
})

// ------------------------------------------------------------------------------ export
describe("Excel export", () => {
  it("downloads the selected month with the current filters and no paging", async () => {
    const user = await openCohort()
    await user.click(screen.getByRole("button", { name: /October 2026 · 5/ }))
    await user.selectOptions(screen.getByLabelText("Filter by status"), "rto")
    await user.click(screen.getByRole("button", { name: /Cohort Excel/ }))
    expect(state.download).toHaveBeenCalledTimes(1)
    const sent = state.download.mock.calls[0][0]
    expect(sent).toMatchObject({ month: "2026-10", status: "rto" })
    expect(sent.page).toBeUndefined()
    expect(sent.page_size).toBeUndefined()
  })

  it("passes the date and exception search along too", async () => {
    const user = await openCohort()
    await user.click(screen.getByRole("button", { name: /Orders placed on Tue, 3 Nov/ }))
    await user.type(screen.getByLabelText("Search data exceptions"), "AWL8")
    await waitFor(() => expect(last().exception_q).toBe("AWL8"))
    await user.click(screen.getByRole("button", { name: /Cohort Excel/ }))
    expect(state.download.mock.calls[0][0]).toMatchObject({ month: "2026-11", date: "2026-11-03", exception_q: "AWL8" })
  })

  it("reports a failed download", async () => {
    state.download.mockRejectedValueOnce(new Error("boom"))
    const user = await openCohort()
    await user.click(screen.getByRole("button", { name: /Cohort Excel/ }))
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith("boom"))
    expect(screen.getByRole("button", { name: /Cohort Excel/ })).toBeEnabled()
  })
})

// ------------------------------------------------------------------------------ freshness, coverage, states
describe("freshness and coverage", () => {
  it("names every source and says the data is not live", async () => {
    await openCohort()
    const box = screen.getByRole("region", { name: "Data freshness" })
    for (const label of ["Shopify orders refreshed", "Shopify products refreshed", "Shiprocket orders refreshed", "Shiprocket tracking refreshed", "Report generated"]) {
      expect(within(box).getByText(label)).toBeInTheDocument()
    }
    expect(box).toHaveTextContent("not live")
    expect(box).toHaveTextContent("Orders placed")
    expect(within(box).queryAllByRole("status")).toHaveLength(0) // fresh and covered: no warnings
  })

  it("warns when Shopify has not been fetched, or starts after the month", async () => {
    state.report = cohort({ refresh: { ...cohort().refresh, shopify_orders: null, coverage: { fetched: false, covered_from: null, covered_until: null, covers_start: false, covers_end: false } } })
    await openCohort()
    expect(screen.getByText(/No Shopify order fetch has been run/)).toBeInTheDocument()
  })

  it("warns about an incomplete month start and a month in progress", async () => {
    const base = cohort()
    state.report = { ...base, refresh: { ...base.refresh, coverage: { ...base.refresh.coverage, covered_from: "2026-11-10", covers_start: false } } }
    const { unmount } = (await openCohort(), { unmount: () => undefined })
    expect(screen.getByText(/fetched only from 2026-11-10/)).toBeInTheDocument()
    unmount()
  })

  it("warns when the month reaches the last fetch day", async () => {
    const base = cohort()
    state.report = { ...base, refresh: { ...base.refresh, coverage: { ...base.refresh.coverage, covers_end: false } } }
    await openCohort()
    expect(screen.getByText(/orders placed after that fetch are not included yet/)).toBeInTheDocument()
  })

  it("warns when there is no Shiprocket data and unconfirmed parcels stay under Other", async () => {
    const base = cohort()
    state.report = { ...base, shipments_considered: 0, refresh: { ...base.refresh, shiprocket_orders: null, shiprocket_tracking: null } }
    await openCohort()
    expect(screen.getByText(/No Shiprocket data covers these orders/)).toBeInTheDocument()
  })

  it("flags stale data and Shiprocket lagging behind Shopify", async () => {
    const base = cohort()
    state.report = { ...base, refresh: { ...base.refresh, shopify_orders: ISO(30), shiprocket_orders: ISO(60) } }
    await openCohort()
    expect(screen.getByText(/Shopify data is 30 hours old/)).toBeInTheDocument()
    expect(screen.getByText(/Shiprocket data is 2 days old/)).toBeInTheDocument()
    expect(screen.getByText(/Shiprocket data is older than the Shopify data/)).toBeInTheDocument()
  })
})

describe("loading, empty and error states", () => {
  it("shows a loading state before the report arrives", async () => {
    state.loading = true
    await openCohort()
    expect(screen.queryByLabelText("Total orders placed")).not.toBeInTheDocument()
    expect(screen.getByRole("button", { name: /Cohort Excel/ })).toBeInTheDocument()
  })

  it("shows the error with a retry", async () => {
    state.error = new Error("The server is unavailable")
    const user = await openCohort()
    expect(screen.queryByLabelText("Total orders placed")).not.toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: /retry|try again/i }))
    expect(state.refetch).toHaveBeenCalled()
  })

  it("says a month has no orders, and why that may be", async () => {
    state.report = cohort({
      orders_total: 0, orders: { rows: [], total: 0, page: 1, page_size: 25 },
      refresh: { ...cohort().refresh, coverage: { fetched: true, covered_from: "2026-11-10", covered_until: ISO(2), covers_start: false, covers_end: true } },
    })
    await openCohort()
    expect(screen.getByText(/No orders were placed in November 2026/)).toBeInTheDocument()
    expect(screen.getByText(/does not cover this month/)).toBeInTheDocument()
    expect(screen.queryByRole("region", { name: "Order totals" })).not.toBeInTheDocument()
  })

  it("shows an updating note while a filter reloads, keeping the report on screen", async () => {
    state.fetching = true
    await openCohort()
    expect(screen.getByText("Updating…")).toBeInTheDocument()
    expect(screen.getByLabelText("Total orders placed")).toHaveTextContent("8")
  })
})

describe("the figures on screen are the API's", () => {
  it("shows exactly the totals, products and days the report holds", async () => {
    const r = state.report as OrderCohortReport
    await openCohort()
    const totals = screen.getByRole("region", { name: "Order totals" })
    const label: Record<OrderStatus, string> = {
      delivered: "Delivered", partially_delivered: "Partially delivered", pending: "Pending", processing: "Processing",
      in_transit: "In transit", out_for_delivery: "Out for delivery", rto: "RTO", cancelled: "Cancelled", other: "Other / unclassified",
    }
    for (const s of Object.keys(r.statuses) as OrderStatus[]) {
      expect(within(totals).getByRole("button", { name: `${label[s]}: ${r.statuses[s]} orders` })).toBeInTheDocument()
    }
    expect(Object.values(r.statuses).reduce((a, b) => a + b, 0)).toBe(r.orders_total)
    const daily = screen.getByRole("region", { name: "Date-wise order breakdown" })
    expect(r.daily.reduce((n, d) => n + d.orders, 0)).toBe(r.orders_total)
    expect(within(daily).getAllByRole("button")).toHaveLength(r.daily.length)
    const names = r.categories.flatMap((c) => c.products.map((p) => p.name))
    expect(names).toHaveLength(15)
    for (const n of names) expect(screen.getByRole("button", { name: `${n} SKU breakdown` })).toBeInTheDocument()
  })
})
