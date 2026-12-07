import { beforeEach, describe, expect, it, vi } from "vitest"
import { screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"

import ShipmentStockPage from "@/app/ims/shipment-stock/page"
import { renderWithProviders } from "@/test-utils/render-with-providers"

const state = vi.hoisted(() => ({
  active: false,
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
      start_at: null, stock_count_reference: state.active ? "COUNT-1" : null, warehouse_code: "402",
    }),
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
  useMovementHistory: () =>
    query({
      items: [{
        ledger_id: "l1", event_type: "shipment_out", trigger: "nimbuspost_webhook", order_id: "order-uuid-1",
        order_number: "#A9", shipment_id: "s1", awb: "NPAWB1", product_id: "product-uuid-1", product: "Beauty Gummies",
        skus: ["SKU-A"], warehouse_code: "402", quantity: 12, quantity_change: -12, count_unit: "Jar",
        previous_stock: 100, new_stock: 88, reference_no: "SHP-1", actor: null, courier_event_at: null, occurred_at: null,
      }],
      total_items: 1, page: 1, page_size: 50,
    }),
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

async function openShipment(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole("tab", { name: "Shipments" }))
  await user.click(screen.getByRole("button", { name: "Open shipment AWB1" }))
  return screen.getByRole("dialog")
}

describe("Shipment Stock page", () => {
  beforeEach(() => {
    state.active = false
    state.oldApi = false
    state.permissions = ["ims.read", "ims.stock.write", "ims.manage"]
    state.detail = detail()
    state.contents.mockReset(); state.retry.mockReset(); state.link.mockReset(); state.dismiss.mockReset(); state.unlink.mockReset(); state.receipt.mockReset(); state.approve.mockReset(); state.manual.mockReset(); state.revoke.mockReset()
  })

  it("says the API is older instead of failing when new fields are missing", () => {
    state.oldApi = true
    renderWithProviders(<ShipmentStockPage />)
    expect(screen.getByRole("alert")).toHaveTextContent("older version")
    expect(screen.getByRole("region", { name: "AWBs linked by staff" })).toHaveTextContent("No AWB has been linked")
    expect(screen.getByRole("region", { name: "Courier deliveries needing review" })).toHaveTextContent("LOSTAWB")
  })

  it("shows waiting work and unmatched AWBs first", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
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

  it("offers no review actions without permission", () => {
    state.permissions = ["ims.read"]
    renderWithProviders(<ShipmentStockPage />)
    for (const name of ["Retry LOSTAWB", "Link LOSTAWB", "Dismiss LOSTAWB", "Unlink LINKED1", "Confirm contents of AWB1"])
      expect(screen.queryByRole("button", { name })).toBeNull()
    expect(screen.getByRole("button", { name: "View AWB1" })).toBeInTheDocument()
  })

  it("says plainly that automation is off and why", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    await user.click(screen.getByRole("tab", { name: "Shipments" }))
    expect(screen.getByRole("status")).toHaveTextContent("Automatic warehouse 402 updates are OFF")
    expect(screen.getByRole("status")).toHaveTextContent("switched off")
    expect(screen.getByRole("table")).toHaveTextContent("These SKUs have no approved conversion. (SKU-Z)")
  })

  it("shows when automation is on", () => {
    state.active = true
    renderWithProviders(<ShipmentStockPage />)
    expect(screen.getByRole("status")).toHaveTextContent("ON")
    expect(screen.getByRole("status")).toHaveTextContent("COUNT-1")
  })

  it("only submits a single-AWB suggestion after staff tick that they checked it", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    const dialog = await openShipment(user)
    expect(within(dialog).getByLabelText("Quantity of SKU-A in this AWB")).toHaveValue("4")
    const button = within(dialog).getByRole("button", { name: "Confirm contents" })
    expect(button).toBeDisabled()
    await user.click(within(dialog).getByRole("checkbox"))
    expect(button).toBeDisabled() // the supplying warehouse is never assumed
    expect(within(dialog).getByText(/until you choose one, stock comes out of warehouse 402/)).toBeInTheDocument()
    await user.selectOptions(within(dialog).getByLabelText("Warehouse that supplied this parcel"), "w251")
    await user.click(within(dialog).getByRole("checkbox"))
    await user.click(button)
    expect(state.contents.mock.calls[0][0]).toEqual({
      lines: [{ order_item_id: "i1", quantity: 4 }],
      warehouse_id: "w251",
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
    await user.selectOptions(within(dialog).getByLabelText("Warehouse that received this parcel"), "w251")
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
      warehouse_id: "w251", // where it arrived, not assumed to be 402
    })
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

  it("shows the audit history with previous and new stock", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    await user.click(screen.getByRole("tab", { name: "Movement history" }))
    const row = screen.getAllByRole("row")[1]
    for (const text of ["Deducted (courier pickup)", "NimbusPost webhook", "#A9", "NPAWB1", "Beauty Gummies", "−12 Jar", "Automatic"])
      expect(row).toHaveTextContent(text)
    expect(within(row).getAllByRole("cell").slice(5, 7).map((c) => c.textContent)).toEqual(["100", "88"])
    expect(within(row).getByTitle("Order ID order-uuid-1")).toBeInTheDocument()
    expect(within(row).getByTitle("Product ID product-uuid-1")).toBeInTheDocument()
  })

  it("shows courier setup checks and alerts", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    await user.click(screen.getByRole("tab", { name: "Courier health" }))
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
    await user.click(screen.getByRole("tab", { name: "SKU conversions" }))
    expect(screen.getByText(/1 of 2 SKUs await approval/)).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Approve SKU-Z" }))
    const dialog = screen.getByRole("dialog")
    expect(within(dialog).getByRole("button", { name: "Approve conversion" })).toBeDisabled()
    expect(dialog).toHaveTextContent("Choose the inventory product")
  })

  it("re-approving keeps explicit values and still needs verification", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ShipmentStockPage />)
    await user.click(screen.getByRole("tab", { name: "SKU conversions" }))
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
    await user.click(screen.getByRole("tab", { name: "SKU conversions" }))
    expect(screen.queryByRole("button", { name: /Approve|Change|Revoke|Add another/ })).not.toBeInTheDocument()
  })
})
