import { beforeEach, describe, expect, it, vi } from "vitest"
import { screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"

import { BulkStockDialog } from "@/components/ims/bulk-stock-dialog"
import { renderWithProviders } from "@/test-utils/render-with-providers"

const state = vi.hoisted(() => ({ save: vi.fn(), picks: 0, picker: null as null | ((i: unknown) => void) }))

vi.mock("@/services/ims", () => ({
  newIdempotencyKey: () => Math.random().toString(16).slice(2).padEnd(12, "0"),
  useBulkStockInward: () => ({ mutateAsync: state.save, isPending: false }),
  useWarehouses: () => ({ data: [{ id: "w1", name: "Royal Palm", code: "251" }, { id: "w2", name: "Office", code: "402" }] }),
  useApprovedUnits: () => ({ isLoading: false, data: { "item-1": "Bottle", "item-2": null } }),
}))
vi.mock("@/components/ims/common", async (original) => ({
  ...(await original<typeof import("@/components/ims/common")>()),
  WarehouseSelect: ({ value, onChange }: { value?: string; onChange: (v: string) => void }) => (
    <select aria-label="warehouse" value={value ?? ""} onChange={(e) => onChange(e.target.value)}>
      <option value="">Select warehouse</option>
      <option value="w1">Royal Palm (251)</option>
      <option value="w2">Office (402)</option>
    </select>
  ),
  ItemPickerDialog: ({ open, onPick, onOpenChange }: { open: boolean; onPick: (i: unknown) => void; onOpenChange: (o: boolean) => void }) =>
    open ? (
      <div>
        <button onClick={() => { onPick({ id: "item-1", name: "Arjuna Plus", sku: "A" }); onOpenChange(false) }}>Pick Arjuna</button>
        <button onClick={() => { onPick({ id: "item-2", name: "Mystery Drops", sku: "M" }); onOpenChange(false) }}>Pick Mystery</button>
      </div>
    ) : null,
}))

const row = (n: number) => screen.getByLabelText(`Row ${n}`)

async function fill(user: ReturnType<typeof userEvent.setup>, n: number, pick: string, warehouse: string, qty: string) {
  await user.click(within(row(n)).getByRole("button", { name: /search product/i }))
  await user.click(screen.getByRole("button", { name: pick }))
  await user.selectOptions(within(row(n)).getByLabelText("warehouse"), warehouse)
  await user.type(within(row(n)).getByLabelText(`Quantity for row ${n}`), qty)
}

describe("Bulk add stock", () => {
  beforeEach(() => state.save.mockReset())

  it("validates each row, reviews, then saves every row in one request", async () => {
    const user = userEvent.setup()
    const onClose = vi.fn()
    renderWithProviders(<BulkStockDialog onClose={onClose} />)
    await user.click(screen.getByRole("button", { name: "Review" }))
    expect(within(row(1)).getByRole("alert")).toHaveTextContent("Row 1: Choose a product.")
    expect(within(row(2)).getByRole("alert")).toHaveTextContent("Row 2: Choose a product.")

    await fill(user, 1, "Pick Arjuna", "w1", "500")
    await fill(user, 2, "Pick Mystery", "w2", "200")
    expect(within(row(1)).getByLabelText("Unit for row 1")).toHaveTextContent("Bottle")
    expect(within(row(2)).getByLabelText("Unit for row 2")).toHaveTextContent("Not approved")

    await user.click(screen.getByRole("button", { name: "Review" }))
    const review = screen.getByRole("table", { name: "Review of stock entries" })
    expect(review).toHaveTextContent("Arjuna Plus")
    expect(review).toHaveTextContent("Royal Palm (251)")
    expect(review).toHaveTextContent("500")
    expect(screen.getByText(/no combined total/)).toBeInTheDocument()

    state.save.mockResolvedValueOnce({ count: 2, items: [], replayed: false })
    await user.click(screen.getByRole("button", { name: "Confirm and save 2 entries" }))
    expect(state.save).toHaveBeenCalledTimes(1)
    const sent = state.save.mock.calls[0][0]
    expect(sent.lines).toEqual([
      { warehouse_id: "w1", item_id: "item-1", quantity: 500, unit: "Bottle" },
      { warehouse_id: "w2", item_id: "item-2", quantity: 200, unit: null },
    ])
    expect(onClose).toHaveBeenCalled()
  })

  it("refuses the same product and warehouse twice", async () => {
    const user = userEvent.setup()
    renderWithProviders(<BulkStockDialog onClose={vi.fn()} />)
    await fill(user, 1, "Pick Arjuna", "w1", "5")
    await fill(user, 2, "Pick Arjuna", "w1", "6")
    await user.click(screen.getByRole("button", { name: "Review" }))
    expect(within(row(2)).getByRole("alert")).toHaveTextContent("already appear in another row")
  })

  it("keeps every entered value and marks the rejected row when the server refuses", async () => {
    const user = userEvent.setup()
    renderWithProviders(<BulkStockDialog onClose={vi.fn()} />)
    await fill(user, 1, "Pick Arjuna", "w1", "500")
    await fill(user, 2, "Pick Mystery", "w2", "200")
    await user.click(screen.getByRole("button", { name: "Review" }))
    state.save.mockRejectedValueOnce({ response: { data: { error: { message: "x", details: { rows: [{ row: 2, message: "Mystery Drops is inactive." }] } } } } })
    await user.click(screen.getByRole("button", { name: /Confirm and save/ }))
    expect(within(row(2)).getByRole("alert")).toHaveTextContent("Row 2: Mystery Drops is inactive.")
    expect(screen.getByLabelText("Quantity for row 1")).toHaveValue(500)
    expect(screen.getByLabelText("Quantity for row 2")).toHaveValue(200)
    // Correcting a value clears the server's marks.
    await user.type(screen.getByLabelText("Quantity for row 2"), "1")
    expect(screen.queryByText(/inactive/)).not.toBeInTheDocument()
  })

  it("adds and removes rows", async () => {
    const user = userEvent.setup()
    renderWithProviders(<BulkStockDialog onClose={vi.fn()} />)
    await user.click(screen.getByRole("button", { name: /add row/i }))
    expect(screen.getByLabelText("Row 3")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Remove row 3" }))
    expect(screen.queryByLabelText("Row 3")).not.toBeInTheDocument()
  })
})
