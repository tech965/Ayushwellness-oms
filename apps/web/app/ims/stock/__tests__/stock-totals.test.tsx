import { describe, expect, it, vi } from "vitest"
import { screen } from "@testing-library/react"

import ImsStockPage from "@/app/ims/stock/page"
import { renderWithProviders } from "@/test-utils/render-with-providers"

const W245 = "w-245"
const W251 = "w-251"

vi.mock("@/lib/auth-context", () => ({ useAuth: () => ({ hasPermission: () => false }) }))
vi.mock("@/services/ims", () => ({
  newIdempotencyKey: () => "k",
  useCategoryOptions: () => ({ data: [] }),
  useStockInward: () => ({ mutateAsync: vi.fn() }),
  useAdjust: () => ({ mutateAsync: vi.fn() }),
  useUpdateItem: () => ({ mutate: vi.fn(), isPending: false }),
  useStock: () => ({
    isLoading: false,
    isError: false,
    error: null,
    refetch: vi.fn(),
    data: {
      page: 1,
      page_size: 25,
      total_items: 1,
      warehouses: [
        { id: W245, code: "245", name: "Royal Palm" },
        { id: W251, code: "251", name: "Royal Palm" },
      ],
      items: [
        {
          id: "paan",
          kind: "finished",
          name: "Herbal Masala — Paan Flavour",
          sku: "AW-HM-PN-60",
          unit: null,
          is_active: true,
          by_warehouse: { [W245]: 4990, [W251]: 4900 },
          total: 9890,
          status: "in_stock",
        },
      ],
      totals: { by_warehouse: { [W245]: 4990, [W251]: 4900 }, total: 9890 },
      excluded_bundle_stock: { by_warehouse: { [W245]: 140, [W251]: 280 }, total: 420 },
    },
  }),
}))
vi.mock("@/components/ims/common", async (original) => ({
  ...(await original<typeof import("@/components/ims/common")>()),
  WarehouseSelect: () => null,
}))

describe("Stock Overview totals", () => {
  it("shows each warehouse's quantity and says which stock is on bundle records", () => {
    renderWithProviders(<ImsStockPage />)
    const row = screen.getAllByRole("row")[1]
    expect(row).toHaveTextContent("4,990")
    expect(row).toHaveTextContent("4,900")
    expect(row).toHaveTextContent("9,890")
    const note = screen.getByLabelText("Bundle stock not listed")
    expect(note).toHaveTextContent("420 units recorded on bundle or kit records")
    expect(note).toHaveTextContent("245: 140, 251: 280")
  })
})
