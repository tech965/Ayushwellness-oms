import { beforeEach, describe, expect, it, vi } from "vitest"
import { screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"

import { RtoReturnsTab, RtoSection } from "@/app/ims/shipment-stock/rto-returns"
import { renderWithProviders } from "@/test-utils/render-with-providers"
import type { RtoBlock, RtoReceipt } from "@/types/ims-shipment-stock"

const state = vi.hoisted(() => ({
  permissions: [] as string[],
  list: null as unknown,
  receive: vi.fn(),
  reconcile: vi.fn(),
}))

const query = (data: unknown) => ({ data, isLoading: false, isError: false, refetch: vi.fn() })
const mutation = (fn: (input: unknown) => void) => ({ mutate: fn, isPending: false, error: null })

vi.mock("@/services/ims-shipment-stock", () => ({
  useRtoReturns: () => query(state.list),
  useReceiveRto: () => mutation(state.receive),
  useReconcileRto: () => mutation(state.reconcile),
}))
vi.mock("@/lib/auth-context", () => ({
  useAuth: () => ({ hasPermission: (p: string) => state.permissions.includes(p) }),
}))

const awaiting = (over: Partial<RtoBlock> = {}): RtoBlock => ({
  applicable: true,
  rto_delivered_at: "2026-12-01T10:00:00+00:00",
  has_deduction: false,
  can_receive: true,
  blocker: null,
  expected: [{ product_key: "p1", product: "Beauty Gummies", count_unit: "Jar", expected_quantity: 6, skus: ["SKU-A"] }],
  receipt: null,
  ...over,
})

const change = (type: string, quantity_change: number) => ({ product: "Beauty Gummies", type, quantity_change, count_unit: "Jar" })

const receipt = (over: Partial<RtoReceipt> = {}): RtoReceipt => ({
  receipt_id: "r1", shipment_id: "s1", order_number: "#A1", awb: "NP1", courier_event_at: null,
  rto_source: "nimbuspost_webhook", confirmed_at: null, confirmed_by: "Staff", notes: null,
  left_warehouse_at: null, stock_count_at: null,
  lines: [{ receipt_line_id: "l1", product: "Beauty Gummies", count_unit: "Jar", expected_quantity: 6, sellable_quantity: 3, damaged_quantity: 2, missing_quantity: 1, skus: ["SKU-A"] }],
  reconciliation: null,
  options: [
    { decision: "still_in_stock", label: "Still counted in stock", changes: [change("damaged", -2), change("missing", -1)] },
    { decision: "already_removed", label: "Already removed from stock", changes: [change("increase", 3)] },
    { decision: "handled_elsewhere", label: "Handled elsewhere", changes: [] },
  ],
  related_entries: [{ occurred_at: null, movement_type: "return_in", product: "Beauty Gummies", quantity_change: 3, reference_no: "RET-1", notes: null }],
  ...over,
})

const section = (block: RtoBlock, canWrite = true) =>
  renderWithProviders(<RtoSection shipmentId="s1" block={block} canWrite={canWrite} />)

describe("NimbusPost returns", () => {
  beforeEach(() => {
    state.permissions = ["ims.read", "ims.stock.write"]
    state.receive.mockReset()
    state.reconcile.mockReset()
  })

  it("shows nothing for other couriers", () => {
    const { container } = section({ applicable: false })
    expect(container.textContent).toBe("")
  })

  it("records a receipt only with explicit counts, within the expected quantity, after confirmation", async () => {
    const user = userEvent.setup()
    section(awaiting())
    expect(screen.getByText("changes no stock")).toBeInTheDocument()
    const sellable = screen.getByLabelText("Returned sellable units of Beauty Gummies")
    const damaged = screen.getByLabelText("Returned damaged units of Beauty Gummies")
    expect(sellable).toHaveValue("")
    expect(damaged).toHaveValue("")
    const review = screen.getByRole("button", { name: "Review receipt" })
    await user.type(sellable, "5")
    await user.type(damaged, "2")
    await user.click(screen.getByRole("checkbox"))
    expect(review).toBeDisabled() // 7 > 6
    await user.clear(damaged)
    await user.type(damaged, "0")
    await user.click(screen.getByRole("checkbox"))
    await user.click(review)
    expect(state.receive).not.toHaveBeenCalled()
    await user.click(screen.getByRole("button", { name: "Record receipt" }))
    expect(state.receive.mock.calls[0][0]).toEqual({
      lines: [{ product_key: "p1", expected_quantity: 6, sellable_quantity: 5, damaged_quantity: 0 }],
      notes: null,
    })
    expect(state.reconcile).not.toHaveBeenCalled()
  })

  it("explains what is missing instead of offering the form", () => {
    section(awaiting({ can_receive: false, blocker: "sku_not_approved", blocker_skus: ["SKU-Z"], expected: [] }))
    expect(screen.getByRole("status")).toHaveTextContent("Approve a unit conversion")
    expect(screen.getByRole("status")).toHaveTextContent("SKU-Z")
    expect(screen.queryByRole("button", { name: "Review receipt" })).not.toBeInTheDocument()
  })

  it("offers no reconciliation without the manage permission", () => {
    section(awaiting({ can_receive: false, receipt: receipt() }))
    expect(screen.getByText(/Awaiting stock reconciliation by an inventory manager/)).toBeInTheDocument()
    expect(screen.queryByRole("radio")).not.toBeInTheDocument()
  })

  it("never preselects a decision and applies only the one chosen", async () => {
    state.permissions = ["ims.read", "ims.manage"]
    const user = userEvent.setup()
    section(awaiting({ can_receive: false, receipt: receipt() }))
    const radios = screen.getAllByRole("radio")
    expect(radios).toHaveLength(3)
    for (const radio of radios) expect(radio).not.toBeChecked()
    expect(screen.getByText(/Other stock entries for these products/)).toBeInTheDocument()
    const review = screen.getByRole("button", { name: "Review reconciliation" })
    await user.type(screen.getByLabelText("What you checked"), "count sheet 4")
    await user.click(screen.getByRole("checkbox"))
    expect(review).toBeDisabled() // nothing chosen
    await user.click(screen.getByRole("radio", { name: /Already removed from stock/ }))
    await user.click(screen.getByRole("checkbox"))
    await user.click(review)
    const dialog = screen.getByRole("alertdialog")
    expect(dialog).toHaveTextContent("Beauty Gummies: +3 Jar (increase)")
    expect(state.reconcile).not.toHaveBeenCalled()
    await user.click(within(dialog).getByRole("button", { name: "Apply" }))
    expect(state.reconcile.mock.calls[0][0]).toEqual({ decision: "already_removed", note: "count sheet 4" })
  })

  it("lists returns with the next step and opens one", async () => {
    state.list = {
      view: "awaiting", page: 1, page_size: 25, total_items: 2,
      counts: { awaiting: 2, unreconciled: 0, reconciled: 0 },
      items: [
        { shipment_id: "s1", receipt_id: null, order_number: "#A1", awb: "NP1", rto_delivered_at: null, has_deduction: false, confirmed_at: null, decision: null },
        { shipment_id: "s2", receipt_id: null, order_number: "#A2", awb: "NP2", rto_delivered_at: null, has_deduction: true, confirmed_at: null, decision: null },
      ],
    }
    const opened = vi.fn()
    const user = userEvent.setup()
    renderWithProviders(<RtoReturnsTab onOpen={opened} />)
    const table = screen.getByRole("table", { name: "NimbusPost returns" })
    expect(table).toHaveTextContent("Count the parcel and record the receipt.")
    expect(table).toHaveTextContent("Confirm the return against its deduction.")
    await user.click(screen.getByRole("button", { name: "Open return NP2" }))
    expect(opened).toHaveBeenCalledWith("s2")
  })
})
