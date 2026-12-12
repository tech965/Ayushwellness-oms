import { describe, expect, it, vi } from "vitest"
import { fireEvent, screen } from "@testing-library/react"

import ImsTransfersPage from "@/app/ims/transfers/page"
import { RemoveProductDialog } from "@/components/ims/remove-product-dialog"
import { renderWithProviders } from "@/test-utils/render-with-providers"

const remove = vi.fn()
const createTransfer = vi.fn()

vi.mock("@/lib/auth-context", () => ({ useAuth: () => ({ hasPermission: () => true }) }))
vi.mock("@/services/ims", () => ({
  newIdempotencyKey: () => "k",
  useRemoveProduct: () => ({ mutate: remove, isPending: false }),
  useCreateTransfer: () => ({ mutate: createTransfer, isPending: false }),
  useTransferDetail: () => ({ data: undefined }),
  useTransfers: () => ({ isLoading: false, isError: false, error: null, refetch: vi.fn(), data: { items: [], page: 1, page_size: 15, total_items: 0 } }),
  useStock: () => ({
    isLoading: false,
    data: {
      items: [
        { id: "empty", name: "Sleep Gummies", total: 0 },
        { id: "held", name: "Paan Flavour", total: 4990 },
      ],
    },
  }),
}))
vi.mock("@/components/ims/common", async (original) => ({
  ...(await original<typeof import("@/components/ims/common")>()),
  WarehouseSelect: () => null,
  LinesEditor: () => null,
}))

describe("Remove product", () => {
  it("only lets a product with no stock be removed, after a confirmation", () => {
    renderWithProviders(<RemoveProductDialog onClose={vi.fn()} />)

    expect(screen.getByRole("button", { name: "Remove Paan Flavour" })).toBeDisabled()
    fireEvent.click(screen.getByRole("button", { name: "Remove Sleep Gummies" }))
    expect(remove).not.toHaveBeenCalled() // asks first
    fireEvent.click(screen.getByRole("button", { name: "Remove product" }))
    expect(remove).toHaveBeenCalledWith("empty", expect.anything())
  })
})

describe("Stock transfer date", () => {
  it("defaults to today and cannot be set after today", () => {
    renderWithProviders(<ImsTransfersPage />)
    const date = screen.getByLabelText("Transfer date") as HTMLInputElement
    const d = new Date()
    const pad = (n: number) => String(n).padStart(2, "0")
    const today = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
    expect(date.value).toBe(today)
    expect(date.max).toBe(today)
  })
})
