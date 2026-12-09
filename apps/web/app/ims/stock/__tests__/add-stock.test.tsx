import { beforeEach, describe, expect, it, vi } from "vitest"
import { screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"

import ImsStockPage from "@/app/ims/stock/page"
import { renderWithProviders } from "@/test-utils/render-with-providers"

const state = vi.hoisted(() => ({ save: vi.fn(), adjust: vi.fn(), picks: 0, keys: 0 }))

vi.mock("@/lib/auth-context", () => ({ useAuth: () => ({ hasPermission: () => true }) }))
vi.mock("@/services/ims", () => ({
  newIdempotencyKey: () => `key-${++state.keys}`,
  useCategoryOptions: () => ({ data: [] }),
  useStock: () => ({ isLoading: true, isError: false, data: undefined, error: null, refetch: vi.fn() }),
  useStockInward: () => ({ mutateAsync: state.save }),
  useAdjust: () => ({ mutateAsync: state.adjust }),
  useUpdateItem: () => ({ mutate: vi.fn(), isPending: false }),
}))
vi.mock("@/components/ims/common", async (original) => ({
  ...(await original<typeof import("@/components/ims/common")>()),
  WarehouseSelect: ({ onChange }: { onChange: (v: string) => void }) => (
    <button type="button" onClick={() => onChange("wh-1")}>Pick warehouse</button>
  ),
  ItemPickerDialog: ({ open, onOpenChange, onPick }: { open: boolean; onOpenChange: (o: boolean) => void; onPick: (i: unknown) => void }) =>
    open ? (
      <button
        type="button"
        onClick={() => {
          const n = ++state.picks
          onPick({ id: `item-${n}`, name: `Product ${n}`, sku: null })
          onOpenChange(false)
        }}
      >
        Choose product
      </button>
    ) : null,
}))

describe("Add stock for several products", () => {
  beforeEach(() => {
    state.save.mockReset()
    state.adjust.mockReset()
    state.picks = 0
    state.keys = 0
  })

  it("saves each row and keeps only the failed one, retried with the same key", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ImsStockPage />)
    await user.click(screen.getByRole("button", { name: "Add / Remove stock" }))
    await user.click(screen.getByRole("button", { name: "Pick warehouse" }))
    await user.click(screen.getByRole("button", { name: /search product or sku/i }))
    await user.click(screen.getByRole("button", { name: "Choose product" }))
    await user.click(screen.getByRole("button", { name: /add another product/i }))
    await user.click(screen.getByRole("button", { name: "Choose product" }))
    expect(screen.getByRole("button", { name: "Save 2 stock entries" })).toBeDisabled()
    await user.type(screen.getByLabelText("Quantity for Product 1"), "5")
    await user.type(screen.getByLabelText("Quantity for Product 2"), "7")

    state.save.mockResolvedValueOnce({ reference_no: "INW-1" }).mockRejectedValueOnce(new Error("boom"))
    await user.click(screen.getByRole("button", { name: "Save 2 stock entries" }))
    expect(state.save.mock.calls.map((c) => [c[0].item_id, c[0].quantity])).toEqual([["item-1", 5], ["item-2", 7]])
    expect(screen.queryByLabelText("Quantity for Product 1")).not.toBeInTheDocument()
    expect(screen.getByRole("alert")).toHaveTextContent("boom")

    state.save.mockResolvedValueOnce({ reference_no: "INW-2" })
    await user.click(screen.getByRole("button", { name: "Save stock entry" }))
    expect(state.save.mock.calls[2][0].idempotency_key).toBe(state.save.mock.calls[1][0].idempotency_key)
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument()
  })

  async function openRemove(user: ReturnType<typeof userEvent.setup>) {
    renderWithProviders(<ImsStockPage />)
    await user.click(screen.getByRole("button", { name: "Add / Remove stock" }))
    await user.click(screen.getByRole("radio", { name: "Remove stock" }))
    await user.click(screen.getByRole("button", { name: "Pick warehouse" }))
    await user.click(screen.getByRole("button", { name: /search product or sku/i }))
    await user.click(screen.getByRole("button", { name: "Choose product" }))
  }

  it("removes stock only with a reason, as an outgoing adjustment, never as a stock-in", async () => {
    const user = userEvent.setup()
    await openRemove(user)
    expect(screen.getByRole("heading", { name: "Remove stock" })).toBeInTheDocument()
    await user.type(screen.getByLabelText("Quantity for Product 1"), "4")
    expect(screen.getByRole("button", { name: "Remove stock" })).toBeDisabled() // no reason yet

    await user.selectOptions(screen.getByLabelText("Reason"), "damaged")
    state.adjust.mockResolvedValueOnce({ reference_no: "ADJ-1" })
    await user.click(screen.getByRole("button", { name: "Remove stock" }))

    expect(state.save).not.toHaveBeenCalled()
    expect(state.adjust).toHaveBeenCalledTimes(1)
    expect(state.adjust.mock.calls[0][0]).toMatchObject({
      warehouse_id: "wh-1",
      item_id: "item-1",
      adjustment_type: "damaged",
      quantity: 4,
    })
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument()
  })

  it("keeps a refused removal (for example not enough stock) for a retry with the same key", async () => {
    const user = userEvent.setup()
    await openRemove(user)
    await user.type(screen.getByLabelText("Quantity for Product 1"), "50")
    await user.selectOptions(screen.getByLabelText("Reason"), "missing")
    state.adjust.mockRejectedValueOnce(new Error("Not enough stock"))
    await user.click(screen.getByRole("button", { name: "Remove stock" }))
    expect(screen.getByRole("alert")).toHaveTextContent("Not enough stock")
    expect(screen.getByRole("radio", { name: "Add stock" })).toBeDisabled() // cannot flip a retry into an addition
    state.adjust.mockResolvedValueOnce({ reference_no: "ADJ-2" })
    await user.click(screen.getByRole("button", { name: "Remove stock" }))
    expect(state.adjust.mock.calls[1][0].idempotency_key).toBe(state.adjust.mock.calls[0][0].idempotency_key)
  })
})
