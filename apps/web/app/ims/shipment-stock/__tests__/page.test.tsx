import { beforeEach, describe, expect, it, vi } from "vitest"
import { screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"

import ShipmentStockPage from "@/app/ims/shipment-stock/page"
import { renderWithProviders } from "@/test-utils/render-with-providers"

const state = vi.hoisted(() => ({
  active: false,
  stockOn: false,
  history: vi.fn(),
  historyData: null as Record<string, unknown> | null,
  summary: null as Record<string, unknown> | null,
  courierDay: vi.fn(),
  applyTable: vi.fn(),
  warehouseStock: vi.fn(),
  permissions: ["ims.read", "ims.stock.write", "ims.manage"],
  oldApi: false,
  detail: null as Record<string, unknown> | null,
  contents: vi.fn(),
  receipt: vi.fn(),
  manual: vi.fn(),
  retry: vi.fn(),
  link: vi.fn(),
  dismiss: vi.fn(),
  unlink: vi.fn(),
  approve: vi.fn(),
  revoke: vi.fn(),
}))

const orderItem = (over: Record<string, unknown> = {}) => ({
  order_item_id: "i1", sku: "SKU-A", product_name: "Gummies", ordered_quantity: 4,
  confirmed_on_other_awbs: 0, remaining_quantity: 4, confirmed_quantity: null, suggested_quantity: 4,
  conversions: [{ product: "Beauty Gummies", units_per_sale: 2, count_unit: "Jar" }], ...over,
})

const detail = (over: Record<string, unknown> = {}) => ({
  shipment_id: "s1", order_id: "o1", order_number: "#A1", awb: "AWB1", status: "blocked",
  reason_code: "contents_unconfirmed", reason_detail: null, contents_confirmed_at: null, ofd_at: null,
  deducted_at: null, rto_delivered_at: null, return_confirmed_at: null, return_notes: null,
  courier_status: "out_for_delivery", active_shipments_for_order: 1, contents_locked: false,
  can_confirm_return: false, can_mark_manual: false, order_items: [orderItem()], movements: [], events: [], ...over,
})

const returning = () =>
  detail({
    status: "awaiting_return_verification", reason_code: null, contents_locked: true, can_confirm_return: true,
    contents_confirmed_at: "2026-11-20T00:00:00+00:00",
    order_items: [orderItem({ confirmed_quantity: 4 })],
    movements: [{ movement_id: "m1", kind: "deduction", product: "Beauty Gummies", quantity: 8, count_unit: "Jar", skus: ["SKU-A"], created_at: null, return: null }],
  })

const query = (data: unknown) => ({ data, isLoading: false, isError: false, refetch: vi.fn() })
const mutation = (fn: (input: unknown) => void) => ({ mutate: fn, isPending: false, error: null })

vi.mock("@/services/ims-shipment-stock", () => ({
  useActivation: () =>
    query({
      active: state.active, blockers: state.active ? [] : ["Automation is switched off (IMS_SHIPMENT_STOCK_ENABLED)."],
      controls: { courier_tracking_ingestion: true, oms_box_inventory: false, warehouse_402_stock: state.stockOn },
      start_at: null, stock_count_reference: state.active ? "COUNT-1" : null, warehouse_code: "402",
    }),
  useStockSummary: () => query(state.summary),
  useCourierDay: (params: { status: string }) => {
    state.courierDay(params)
    const ofd = params.status === "picked_up"
    return query({
      day: "2026-12-10", status: params.status, total_items: 1, page: 1, page_size: 25,
      items: [{
        shipment_id: ofd ? "c1" : "c2", order_number: ofd ? "#OFD1" : "#RTO1", awb: ofd ? "OFDAWB1" : "RTOAWB1",
        courier: "Shiprocket", latest_status: ofd ? "picked_up" : "rto_delivered",
        event_at: "2026-12-10T05:00:00+00:00", picked_up_at: ofd ? "2026-12-10T05:00:00+00:00" : null,
        rto_delivered_at: ofd ? null : "2026-12-10T05:00:00+00:00",
        lines: [{ product: "Herbal Masala Paan", sku: "AW-HM-PN-60", ordered_quantity: 2, in_this_parcel: null, sku_mapped: !ofd }],
        expected: [{ product: "Paan Flavour", unit: "Outer", units: 2 }],
        deducted: ofd ? [] : [{ product: "Herbal Masala", sku: "AW-HM-PN-60", quantity: 2, count_unit: "Pouch", at: null }],
        added: [],
        stock_status: ofd ? "no_movement" : "rto_awaiting_receipt", stock_reason: null,
        unmapped_skus: ofd ? ["AW-HM-PN-60"] : [], issues: ofd ? ["sku_not_mapped"] : [],
        parcels_for_order: 1, looks_like_test_data: false,
      }],
      unmatched: ofd ? [{ courier: "Shiprocket", awb: "LOSTAWB9", courier_order: "SR-9", latest_status: "out_for_delivery",
        event_at: "2026-12-10T04:00:00+00:00", time_from_courier: true, deliveries: 2 }] : [],
    })
  },
  useShipmentStockList: () =>
    query({ items: [{ ...detail(), reason_code: "sku_not_approved", reason_detail: { skus: ["SKU-Z"] } }], total_items: 1, page: 1, page_size: 25, counts: {} }),
  useShipmentLookup: () => query([]),
  useShipmentStockDetail: () => query(state.detail),
  useConfirmContents: () => mutation(state.contents),
  useConfirmReturn: () => mutation(state.receipt),
  useHandleManually: () => mutation(state.manual),
  useCourierSetup: () =>
    query({
      checked_at: "", scope: "This API process only.",
      common: [{ key: "live_mode", label: "Tracking is stored (live mode off)", ok: true, detail: "off" }],
      shiprocket: { checks: [{ key: "last_sync", label: "Latest Shiprocket sync", ok: false, detail: "ndr: failed (authorization_error: lacks permission)" }] },
      nimbuspost: { checks: [{ key: "integration", label: "NimbusPost integration record", ok: false, detail: "Missing: every NimbusPost webhook is answered 404." }] },
    }),
  useCourierAlerts: () =>
    query({
      damaged_or_lost: [{ kind: "Lost", courier: "NimbusPost", shipment_id: "s9", order_number: "#L1", awb: "NPLT", reported_at: null, courier_status: "in_transit", message: "lost" }],
      stale: [], stale_days: 7, limit: 200,
    }),
  useMovementHistory: (params: unknown) => {
    state.history(params)
    return query(state.historyData)
  },
  useRetryShipment: () => mutation(vi.fn()),
  useCourierActivity: () => {
    const data: Record<string, unknown> = {
      counts: {
        deductions: 1, restorations: 0, blocked: 1, needs_review: 0, pending_contents: 1, pending_returns: 0,
        unmatched: 1, failed: 0, stale: 0, open_deliveries: 1, duplicates_7_days: 3, other_source_events: 5,
      },
      courier_events: [],
      webhooks: [],
      unmatched: [{
        webhook_event_id: "w1", courier: "Shiprocket", awb: "LOSTAWB", courier_order: "#A1", courier_status: "OUT FOR DELIVERY",
        received_at: null, outcome: "unmatched", reason: "awb_differs_from_order_shipment", attempts: 0, can_link: true, deliveries: 2,
      }],
      pending_contents: [{ shipment_id: "s1", order_number: "#A1", awb: "AWB1", courier_status: "out_for_delivery", stock_status: null, reason_code: null }],
      pending_returns: [],
      page_size: 25,
      linked: [{ shipment_id: "s7", awb: "LINKED1", order_number: "#A7", linked_at: null, can_unlink: true }],
    }
    if (state.oldApi) {
      delete data.linked
      delete data.page_size
    }
    return query(data)
  },
  useRetryDelivery: () => mutation(state.retry),
  useLinkAwb: () => mutation(state.link),
  useDismissDelivery: () => mutation(state.dismiss),
  useUnlinkAwb: () => mutation(state.unlink),
  useLinkCandidates: (_id: string, order: string) =>
    query(order ? {
      awb: "LOSTAWB", order: { id: "o1", order_number: "#A1", status: "confirmed", cancelled: false },
      order_items: [{ sku: "SKU-A", product_name: "Gummies", quantity: 4 }],
      shipments: [
        { shipment_id: "sh-blank", reference: "SR-2", shiprocket_shipment_id: "SR-2", awb: null, courier_status: "pending", source: "shiprocket", contents: [{ sku: "SKU-A", quantity: 2 }], contents_confirmed_at: "2026-11-01T00:00:00+00:00", selectable: true, why_not: null },
        { shipment_id: "sh-used", reference: "SR-1", shiprocket_shipment_id: "SR-1", awb: "AWB1", courier_status: "in_transit", source: "shiprocket", contents: [], contents_confirmed_at: null, selectable: false, why_not: "It already has AWB AWB1." },
      ],
      can_create_new: true,
    } : undefined),
  useRtoReturns: () => query({ view: "awaiting", items: [], total_items: 0, page: 1, page_size: 25, counts: { awaiting: 0, unreconciled: 0, reconciled: 0 } }),
  useReceiveRto: () => mutation(vi.fn()),
  useReconcileRto: () => mutation(vi.fn()),
  useSkuRules: () =>
    query([
      { sku: "SKU-A", variant_title: "2 Jars", approved: true, components: [{ ims_item_id: "x", product: "Beauty Gummies", units_per_sale: 2, count_unit: "Jar", approved_at: null }] },
      { sku: "SKU-Z", variant_title: null, approved: false, components: [] },
    ]),
  useApproveSkuRule: () => mutation(state.approve),
  useVerifiedTable: () =>
    query({
      counts: { ready: 42, replace: 1, held: 4, approved: 0 },
      items: [
        { sku: "AW-SG-GM-60", product: "Sleep Gummies (30)", category: "x", unit: "Outer", units_per_sale: 2, stock_sku: "AW-SG-GM-30", stock_item_id: "i", state: "ready", reason: null },
        { sku: "AW-HM-PN-21", product: "Paan Flavour", category: "x", unit: "Outer", units_per_sale: 21, stock_sku: "AW-HM-PN-180", stock_item_id: "p", state: "ready", reason: null },
        { sku: "ARJ-PLS-30", product: "Arjuna Plus Tablets", category: "x", unit: "Outer", units_per_sale: 1, stock_sku: "ARJ-PLS-30", stock_item_id: "a", state: "replace", reason: "An approved rule differs from the verified table; it is replaced." },
        { sku: "AW-HM-RG-60", product: "Royal Tobacco Flavour", category: "x", unit: "Outer", units_per_sale: 1, stock_sku: "AW-HM-RG-60", stock_item_id: null, state: "held", reason: "No active IMS stock record for Royal Tobacco Flavour (AW-HM-RG-60)." },
      ],
    }),
  useWarehouseStock: (day?: string) => {
    state.warehouseStock(day)
    return query({
      day: day ?? "2026-12-10",
      warehouse_code: "402",
      totals: { balance: 1320, deducted: 6, added: 2 },
      items: [
        { item_id: "p", sku: "AW-HM-PN-180", name: "Paan 180", product: "Paan Flavour", unit: "Outer", balance: 1320, deducted: 6, added: 2, in_sku_table: true },
        { item_id: "b", sku: "GTDT-BDL1", name: "Gut & Detox Bundle", product: null, unit: null, balance: 45, deducted: 0, added: 0, in_sku_table: false },
      ],
    })
  },
  useApplyVerifiedTable: () => mutation(state.applyTable),
  useRevokeSkuRule: () => mutation(state.revoke),
}))
vi.mock("@/lib/auth-context", () => ({
  useAuth: () => ({ hasPermission: (p: string) => state.permissions.includes(p) }),
}))
vi.mock("@/services/ims", () => ({
  useCatalogVariantSearch: () => query([]),
  useItemSearch: () => query([]),
  useItemDetail: () => query(undefined),
  useWarehouses: () =>
    query([
      { id: "w402", code: "402", name: "Office", is_active: true },
      { id: "w251", code: "251", name: "Palm", is_active: true },
    ]),
  resolveFinishedItem: vi.fn(),
}))

/** The review queues, parcels, SKU conversions and courier health live under "More". */
async function goMore(user: ReturnType<typeof userEvent.setup>, inner: string) {
  await user.click(screen.getByRole("tab", { name: "More" }))
  await user.click(screen.getByRole("tab", { name: inner }))
}

async function openShipment(user: ReturnType<typeof userEvent.setup>) {
  await goMore(user, "Parcels")
  await user.click(screen.getByRole("button", { name: "Open shipment AWB1" }))
  return screen.getByRole("dialog")
}

describe("Shipment Stock page", () => {
  beforeEach(() => {
    state.active = false
    state.stockOn = false
    state.history.mockReset()
    state.historyData = {
      items: [
        {
          ledger_id: "l1", kind: "deduction", event_type: "shipment_out", trigger: "shiprocket_webhook", order_id: "o-1",
          order_number: "#A9", shipment_id: "s1", awb: "NPAWB1", product_id: "p-1", product: "Beauty Gummies", sku: "SKU-A",
          skus: ["SKU-A"], courier: "NimbusPost", looks_like_test_data: false, warehouse_code: "402", quantity: 12,
          quantity_change: -12, count_unit: "Jar", previous_stock: 100, new_stock: 88, reference_no: "SHP-1", actor: null,
          courier_event_at: null, occurred_at: "2026-12-09T10:00:00+00:00",
        },
        {
          ledger_id: "l2", kind: "restoration", event_type: "shipment_return_in", trigger: "staff_return_receipt", order_id: "o-2",
          order_number: "#B2", shipment_id: "s2", awb: "SRAWB2", product_id: "p-1", product: "Beauty Gummies", sku: "SKU-A",
          skus: ["SKU-A"], courier: "Shiprocket", looks_like_test_data: true, warehouse_code: "402", quantity: 5,
          quantity_change: 5, count_unit: "Jar", previous_stock: 88, new_stock: 93, reference_no: "SHP-2", actor: "Staff",
          courier_event_at: null, occurred_at: "2026-12-09T12:00:00+00:00",
        },
      ],
      total_items: 2, totals: { deducted_units: 12, added_units: 5 }, page: 1, page_size: 25,
    }
    state.summary = {
      warehouse_code: "402", deductions: { entries: 3, units: 36 }, additions: { entries: 1, units: 5 },
      awaiting_receipt: 0, test_entries: 0,
      today: { day: "2026-12-10", picked_up_shipments: 123, rto_delivered_shipments: 6,
        deductions: { entries: 0, units: 0 }, additions: { entries: 0, units: 0 }, unmatched_awbs: 3 },
    }
    state.courierDay.mockReset()
    state.applyTable.mockReset()
    state.oldApi = false
    state.permissions = ["ims.read", "ims.stock.write", "ims.manage"]
    state.detail = detail()
    state.contents.mockReset(); state.retry.mockReset(); state.link.mockReset(); state.dismiss.mockReset(); state.unlink.mockReset(); state.receipt.mockReset(); state.approve.mockReset(); state.manual.mockReset(); state.revoke.mockReset()
  })

  it("says the API is older instead of failing when new fields are missing", async () => {
    state.oldApi = true
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    await goMore(user, "Needs attention")
    expect(screen.getByRole("alert")).toHaveTextContent("older version")
    expect(screen.getByRole("region", { name: "AWBs linked by staff" })).toHaveTextContent("No AWB has been linked")
    expect(screen.getByRole("region", { name: "Courier deliveries needing review" })).toHaveTextContent("LOSTAWB")
  })

  it("shows waiting work and unmatched AWBs first", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    await goMore(user, "Needs attention")
    const unmatched = screen.getByRole("region", { name: "Courier deliveries needing review" })
    expect(unmatched).toHaveTextContent("LOSTAWB")
    expect(unmatched).toHaveTextContent("second parcel")
    expect(screen.getByRole("region", { name: "Pending parcel-content confirmations" })).toHaveTextContent("AWB1")
    expect(screen.getByRole("region", { name: "Recent courier events" })).toHaveTextContent("never move warehouse stock")
    await user.click(screen.getByRole("button", { name: "Retry LOSTAWB" }))
    expect(state.retry.mock.calls[0][0]).toBe("w1")
  })

  it("links only to a parcel staff choose, after showing it and a check", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    await goMore(user, "Needs attention")
    await user.click(screen.getByRole("button", { name: "Link LOSTAWB" }))
    const dialog = screen.getByRole("dialog")
    expect(within(dialog).getByLabelText("OMS order number")).toHaveValue("") // never pre-filled
    expect(within(dialog).queryByRole("button", { name: "Link AWB" })).toBeNull()
    await user.type(within(dialog).getByLabelText("OMS order number"), "#A1")
    await user.click(within(dialog).getByRole("button", { name: "Find order" }))
    expect(dialog).toHaveTextContent("Order #A1 · AWB LOSTAWB")
    expect(dialog).toHaveTextContent("SKU-A × 2")
    expect(within(dialog).getByLabelText("Shipment SR-1")).toBeDisabled()
    const button = within(dialog).getByRole("button", { name: "Link AWB" })
    expect(button).toBeDisabled() // nothing is chosen for them
    await user.click(within(dialog).getByLabelText("Shipment SR-2"))
    expect(dialog).toHaveTextContent("This confirmation will be removed")
    expect(button).toBeDisabled()
    await user.click(within(dialog).getByRole("checkbox"))
    await user.click(button)
    expect(state.link.mock.calls[0][0]).toEqual({ webhookEventId: "w1", order_number: "#A1", shipment_id: "sh-blank" })
  })

  it("unlinks and dismisses only with a written reason", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    await goMore(user, "Needs attention")
    await user.click(screen.getByRole("button", { name: "Unlink LINKED1" }))
    let dialog = screen.getByRole("dialog")
    expect(within(dialog).getByRole("button", { name: "Unlink" })).toBeDisabled()
    await user.type(within(dialog).getByLabelText("Reason"), "wrong order")
    await user.click(within(dialog).getByRole("button", { name: "Unlink" }))
    expect(state.unlink.mock.calls[0][0]).toEqual({ shipmentId: "s7", reason: "wrong order" })
    await user.keyboard("{Escape}")
    await user.click(screen.getByRole("button", { name: "Dismiss LOSTAWB" }))
    dialog = screen.getByRole("dialog")
    await user.type(within(dialog).getByLabelText("Reason"), "not ours")
    await user.click(within(dialog).getByRole("button", { name: "Dismiss" }))
    expect(state.dismiss.mock.calls[0][0]).toEqual({ webhookEventId: "w1", reason: "not ours" })
  })

  it("offers no review actions without permission", async () => {
    state.permissions = ["ims.read"]
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    await goMore(user, "Needs attention")
    for (const name of ["Retry LOSTAWB", "Link LOSTAWB", "Dismiss LOSTAWB", "Unlink LINKED1", "Confirm contents of AWB1"])
      expect(screen.queryByRole("button", { name })).toBeNull()
    expect(screen.getByRole("button", { name: "View AWB1" })).toBeInTheDocument()
  })

  it("shows one simple summary box and no configuration warnings when automation is off", async () => {
    renderWithProviders(<ShipmentStockPage />)
    const box = screen.getByRole("region", { name: "Courier Stock Automation summary" })
    expect(box).toHaveTextContent(/Warehouse 402 stock automation:\s*OFF/)
    expect(box).toHaveTextContent(/Courier tracking:\s*ON/)
    expect(box).toHaveTextContent(/OMS box inventory automation:\s*OFF/)
    expect(box).toHaveTextContent("Total deductions")
    expect(box).toHaveTextContent("36")
    expect(box).toHaveTextContent("Total RTO additions")
    expect(box).toHaveTextContent("5")
    // none of the old clutter, and never an environment-variable name
    expect(screen.queryByRole("status")).toBeNull()
    expect(screen.queryByRole("alert")).toBeNull()
    expect(document.body).not.toHaveTextContent("IMS_SHIPMENT_STOCK")
    expect(document.body).not.toHaveTextContent("switched off")
    for (const gone of ["Courier deliveries needing review", "Pending parcel-content confirmations",
      "Pending RTO return confirmations", "AWBs linked by staff", "Recent webhook deliveries", "Recent courier events"])
      expect(screen.queryByText(gone)).toBeNull()
    for (const gone of ["Repeats ignored", "Failed deliveries", "Unmatched AWBs", "Contents to confirm", "Returns to confirm"])
      expect(screen.queryByText(new RegExp(gone, "i"))).toBeNull()
  })

  it("shows automation as ON only when the server says so, and a pending count only when there is one", () => {
    state.stockOn = true
    state.summary = { ...state.summary, awaiting_receipt: 2, test_entries: 1 }
    renderWithProviders(<ShipmentStockPage />)
    const box = screen.getByRole("region", { name: "Courier Stock Automation summary" })
    expect(box).toHaveTextContent(/Warehouse 402 stock automation:\s*ON/)
    expect(box).toHaveTextContent("Pending stock movements")
    expect(box).toHaveTextContent("Includes 1 test entry")
  })

  it("keeps the pending metric hidden when nothing is waiting", () => {
    renderWithProviders(<ShipmentStockPage />)
    expect(screen.queryByText("Pending stock movements")).toBeNull()
  })

  it("lists deductions and RTO additions together in Inventory History", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    await user.click(screen.getByRole("tab", { name: "Inventory History" }))
    await user.click(screen.getByRole("radio", { name: "All inventory movements" }))
    const rows = screen.getAllByRole("row")
    expect(rows[0]).toHaveTextContent("Movement")
    expect(rows[1]).toHaveTextContent("#A9")
    expect(rows[1]).toHaveTextContent("NPAWB1")
    expect(rows[1]).toHaveTextContent("Beauty Gummies")
    expect(rows[1]).toHaveTextContent("SKU-A")
    expect(rows[1]).toHaveTextContent("Deduction")
    expect(rows[1]).toHaveTextContent("−12")
    expect(rows[1]).toHaveTextContent("402")
    expect(rows[1]).toHaveTextContent("NimbusPost")
    expect(rows[2]).toHaveTextContent("RTO Addition")
    expect(rows[2]).toHaveTextContent("+5")
    expect(rows[2]).toHaveTextContent("Shiprocket")
    expect(within(rows[2]).getByText("Test")).toBeInTheDocument() // demo data is labelled
    expect(screen.getByText(/12 units deducted · 5 units added back/)).toBeInTheDocument()
  })

  it("filters Inventory History on the server by movement, search and page size", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    await user.click(screen.getByRole("tab", { name: "Inventory History" }))
    await user.click(screen.getByRole("radio", { name: "All inventory movements" }))
    expect(state.history.mock.calls.at(-1)?.[0]).toMatchObject({ q: "", page: 1, page_size: 25 })
    await user.type(screen.getByPlaceholderText("Search order, AWB, product or SKU"), "NPAWB1")
    await vi.waitFor(() => expect(state.history.mock.calls.at(-1)?.[0]).toMatchObject({ q: "NPAWB1", page: 1 }))
    await user.click(screen.getAllByRole("combobox")[0]) // the movement filter
    await user.click(await screen.findByRole("option", { name: "RTO additions" }))
    await vi.waitFor(() => expect(state.history.mock.calls.at(-1)?.[0]).toMatchObject({ kind: "restoration" }))
  })

  it("shows today's courier numbers beside the actual stock moved", () => {
    renderWithProviders(<ShipmentStockPage />)
    const today = screen.getByLabelText("Today")
    expect(today).toHaveTextContent("Today's Picked Up shipments123")
    expect(today).toHaveTextContent("Today's RTO Delivered shipments6")
    expect(today).toHaveTextContent("Today's stock deductions0")
    expect(today).toHaveTextContent("Today's RTO stock additions0")
  })

  it("lists today's Picked Up shipments even without stock movement, and AWBs the OMS lacks", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    await user.click(screen.getByRole("tab", { name: "Inventory History" }))
    await user.click(screen.getByRole("radio", { name: "Picked Up" }))
    expect(state.courierDay.mock.calls.at(-1)?.[0]).toMatchObject({ status: "picked_up", page: 1 })
    const row = screen.getAllByRole("row")[1]
    for (const text of ["#OFD1", "OFDAWB1", "Shiprocket", "Out for delivery", "AW-HM-PN-60 × 2", "2 Outer Paan Flavour", "No stock movement", "No stock rule"])
      expect(row).toHaveTextContent(text)
    const lost = screen.getByRole("region", { name: "AWBs not found in the OMS" })
    expect(lost).toHaveTextContent("LOSTAWB9")
    expect(lost).toHaveTextContent("SR-9")
  })

  it("shows the real deduction and the awaiting-receipt state for today's RTO Delivered", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    await user.click(screen.getByRole("tab", { name: "Inventory History" }))
    await user.click(screen.getByRole("radio", { name: "RTO Delivered" }))
    expect(state.courierDay.mock.calls.at(-1)?.[0]).toMatchObject({ status: "rto_delivered" })
    const row = screen.getAllByRole("row")[1]
    expect(row).toHaveTextContent("RTO delivered")
    expect(row).toHaveTextContent("−2")
    expect(row).toHaveTextContent("Deducted · RTO awaiting receipt")
    expect(screen.queryByRole("region", { name: "AWBs not found in the OMS" })).toBeNull()
  })

  it("opens Inventory History on today's shipments, OFD and RTO Delivered together", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    await user.click(screen.getByRole("tab", { name: "Inventory History" }))
    expect(screen.getByRole("radio", { name: "Shipments by day" })).toHaveAttribute("aria-checked", "true")
    expect(state.courierDay.mock.calls.at(-1)?.[0]).toMatchObject({ status: undefined, day: undefined, page: 1 })
    expect(screen.getByText(/automation is OFF, so nothing is recorded automatically yet/)).toBeInTheDocument()
  })

  it("opens any earlier day as history, but never a future day", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    await user.click(screen.getByRole("tab", { name: "Inventory History" }))
    expect(screen.getByRole("button", { name: "Next day" })).toBeDisabled()
    await user.click(screen.getByRole("button", { name: "Previous day" }))
    const day = state.courierDay.mock.calls.at(-1)?.[0].day as string
    expect(day).toMatch(/^\d{4}-\d{2}-\d{2}$/)
    expect(screen.getByRole("button", { name: "Next day" })).toBeEnabled()
    await user.click(screen.getByRole("button", { name: "Today" }))
    expect(state.courierDay.mock.calls.at(-1)?.[0]).toMatchObject({ day: undefined })
  })

  it("shows Warehouse 402 stock in Outers with the day's courier movements", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    await user.click(screen.getByRole("tab", { name: "Inventory History" }))
    await user.click(screen.getByRole("radio", { name: "Warehouse 402 stock" }))
    expect(screen.getByText(/1,320 Outers/)).toBeInTheDocument()
    const rows = screen.getAllByRole("row")
    expect(rows[1]).toHaveTextContent("Paan Flavour")
    expect(rows[1]).toHaveTextContent("−6")
    expect(rows[1]).toHaveTextContent("+2")
    expect(rows[2]).toHaveTextContent("Not in SKU table")
  })

  it("applies the verified SKU table only after confirmation, and shows what is held", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    await goMore(user, "SKU conversions")
    const box = screen.getByRole("region", { name: "Verified SKU table" })
    expect(box).toHaveTextContent("43 to approve (1 replacing a different rule)")
    expect(box).toHaveTextContent("AW-HM-RG-60: No active IMS stock record")
    expect(box).toHaveTextContent("AW-HM-PN-21Paan Flavour21 OutersAW-HM-PN-180Ready")
    await user.click(within(box).getByRole("button", { name: "Approve 43 conversions" }))
    expect(state.applyTable).not.toHaveBeenCalled()
    await user.click(screen.getByRole("button", { name: "Approve" }))
    expect(state.applyTable).toHaveBeenCalledTimes(1)
  })

  it("says so plainly when there are no inventory movements yet", async () => {
    state.historyData = { items: [], total_items: 0, totals: { deducted_units: 0, added_units: 0 }, page: 1, page_size: 25 }
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    await user.click(screen.getByRole("tab", { name: "Inventory History" }))
    await user.click(screen.getByRole("radio", { name: "All inventory movements" }))
    expect(screen.getByText("No inventory movements recorded yet.")).toBeInTheDocument()
  })

  it("only submits a single-AWB suggestion after staff tick that they checked it", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    const dialog = await openShipment(user)
    expect(within(dialog).getByLabelText("Quantity of SKU-A in this AWB")).toHaveValue("4")
    const button = within(dialog).getByRole("button", { name: "Confirm contents" })
    expect(button).toBeDisabled()
    expect(within(dialog).queryByLabelText("Warehouse that supplied this parcel")).not.toBeInTheDocument()
    await user.click(within(dialog).getByRole("checkbox"))
    await user.click(button)
    // No warehouse is chosen or sent: shipment stock is always warehouse 402.
    expect(state.contents.mock.calls[0][0]).toEqual({
      lines: [{ order_item_id: "i1", quantity: 4 }],
    })
  })

  it("never pre-fills a split order and rejects more than remains", async () => {
    state.detail = detail({
      active_shipments_for_order: 2,
      order_items: [orderItem({ suggested_quantity: null, confirmed_on_other_awbs: 3, remaining_quantity: 1 })],
    })
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    const dialog = await openShipment(user)
    const input = within(dialog).getByLabelText("Quantity of SKU-A in this AWB")
    expect(input).toHaveValue("")
    await user.type(input, "2")
    await user.click(within(dialog).getByRole("checkbox"))
    expect(within(dialog).getByRole("button", { name: "Confirm contents" })).toBeDisabled()
    expect(dialog).toHaveTextContent("more than this order still has")
  })

  it("requires explicit return counts, caps them and asks before restoring", async () => {
    state.detail = returning()
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    const dialog = await openShipment(user)
    const sellable = within(dialog).getByLabelText("Sellable units of Beauty Gummies")
    const damaged = within(dialog).getByLabelText("Damaged units of Beauty Gummies")
    expect(sellable).toHaveValue("")
    expect(damaged).toHaveValue("")
    const review = within(dialog).getByRole("button", { name: "Review return receipt" })
    expect(within(dialog).queryByLabelText("Warehouse that received this parcel")).not.toBeInTheDocument()
    await user.click(within(dialog).getByRole("checkbox"))
    expect(review).toBeDisabled()
    await user.type(sellable, "7")
    await user.type(damaged, "2")
    await user.click(within(dialog).getByRole("checkbox"))
    expect(review).toBeDisabled() // 9 > 8 deducted
    await user.clear(damaged)
    await user.type(damaged, "0")
    await user.click(within(dialog).getByRole("checkbox"))
    await user.click(review)
    expect(state.receipt).not.toHaveBeenCalled()
    await user.click(screen.getByRole("button", { name: "Confirm receipt" }))
    expect(state.receipt.mock.calls[0][0]).toEqual({
      lines: [{ movement_id: "m1", sellable_quantity: 7, damaged_quantity: 0 }], notes: null,
    })  // no warehouse is sent: the stock goes back to warehouse 402
  })

  it("marks a parcel as handled manually only with a note and a second confirmation", async () => {
    state.detail = detail({ status: "needs_review", reason_code: "delivered_without_pickup", can_mark_manual: true })
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    const dialog = await openShipment(user)
    expect(dialog).toHaveTextContent("no courier pickup scan")
    const button = within(dialog).getByRole("button", { name: "Mark as handled manually" })
    expect(button).toBeDisabled()
    await user.type(within(dialog).getByLabelText(/done by hand/), "Adjusted by hand")
    await user.click(button)
    expect(state.manual).not.toHaveBeenCalled()
    await user.click(screen.getByRole("button", { name: "Mark as manual" }))
    expect(state.manual.mock.calls[0][0]).toBe("Adjusted by hand")
  })

  it("shows courier setup checks and alerts", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    await goMore(user, "Courier health")
    expect(screen.getByRole("listitem", { name: "Latest Shiprocket sync" })).toHaveTextContent("Action needed")
    expect(screen.getByRole("listitem", { name: "Tracking is stored (live mode off)" })).toHaveTextContent("OK")
    expect(screen.getByRole("listitem", { name: "NimbusPost integration record" })).toHaveTextContent("404")
    expect(screen.getByText("NPLT")).toBeInTheDocument()
    expect(screen.getByText(/Every unfinished NimbusPost shipment has a recent update/)).toBeInTheDocument()
  })

  it("is view-only without the stock permission", async () => {
    state.permissions = ["ims.read"]
    state.detail = returning()
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    const dialog = await openShipment(user)
    expect(dialog).toHaveTextContent("view this shipment but not change it")
    expect(within(dialog).queryByRole("button", { name: /confirm|review|check again/i })).not.toBeInTheDocument()
  })

  it("lists SKUs awaiting approval and gives no default conversion", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    await goMore(user, "SKU conversions")
    expect(screen.getByText(/1 of 2 SKUs await approval/)).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Approve SKU-Z" }))
    const dialog = screen.getByRole("dialog")
    expect(within(dialog).getByRole("button", { name: "Approve conversion" })).toBeDisabled()
    expect(dialog).toHaveTextContent("Choose the inventory product")
  })

  it("re-approving keeps explicit values and still needs verification", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    await goMore(user, "SKU conversions")
    await user.click(screen.getByRole("button", { name: "Change SKU-A" }))
    const dialog = screen.getByRole("dialog")
    const units = within(dialog).getByLabelText("Units per sale of Beauty Gummies")
    await user.clear(units)
    await user.click(within(dialog).getByRole("checkbox"))
    expect(within(dialog).getByRole("button", { name: "Approve conversion" })).toBeDisabled()
    await user.type(units, "3")
    await user.click(within(dialog).getByRole("checkbox"))
    await user.click(within(dialog).getByRole("button", { name: "Approve conversion" }))
    expect(state.approve.mock.calls[0][0]).toEqual({
      sku: "SKU-A", components: [{ ims_item_id: "x", units_per_sale: 3, count_unit: "Jar" }],
    })
  })

  it("hides approval controls without the manage permission", async () => {
    state.permissions = ["ims.read", "ims.stock.write"]
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    await goMore(user, "SKU conversions")
    expect(screen.queryByRole("button", { name: /Approve|Change|Revoke|Add another/ })).not.toBeInTheDocument()
  })
})
