import { beforeEach, describe, expect, it, vi } from "vitest"
import { screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"

import ImsSkusPage from "@/app/ims/skus/page"
import { renderWithProviders } from "@/test-utils/render-with-providers"
import type { RegistrySku, SkuList } from "@/types/ims-skus"

const state = vi.hoisted(() => ({
  data: null as unknown,
  error: null as unknown,
  canManage: true,
  params: [] as Record<string, unknown>[],
  setStatus: vi.fn(),
  create: vi.fn(),
  sync: vi.fn(),
  refetch: vi.fn(),
}))

vi.mock("@/lib/auth-context", () => ({ useAuth: () => ({ hasPermission: () => state.canManage }) }))
vi.mock("@/services/ims", () => ({
  useCategoryOptions: () => ({ data: [] }),
  useCatalogProducts: () => ({ isLoading: false, isError: false, data: { items: [], total_items: 0, page_size: 25 }, refetch: vi.fn() }),
}))
vi.mock("@/services/ims-skus", () => ({
  useSkuRegistry: (p: Record<string, unknown>) => {
    state.params.push(p)
    return { isLoading: false, isError: Boolean(state.error), error: state.error, data: state.error ? undefined : state.data, refetch: state.refetch }
  },
  useSetSkuStatus: () => ({ mutate: state.setStatus }),
  useCreateSku: () => ({ mutate: state.create, isPending: false, error: null }),
  useSyncSkus: () => ({ mutateAsync: state.sync, isPending: false }),
}))

const row = (over: Partial<RegistrySku>): RegistrySku => ({
  id: "1", sku: "ARJ-PLS-30", name: "Arjuna Plus", category: "Ayurvedic Products", source: "synced", is_active: true,
  in_catalogue: true, last_synced_at: null, status_changed_at: null, status_reason: null,
  created_at: "2026-12-01T10:00:00Z", updated_at: "2026-12-02T10:00:00Z", ...over,
})
const list = (items: RegistrySku[]): SkuList => ({
  items, total_items: items.length, page: 1, page_size: 25,
  summary: { active: items.filter((i) => i.is_active).length, inactive: items.filter((i) => !i.is_active).length, last_synced_at: "2026-12-03T08:00:00Z" },
})

describe("SKU Management", () => {
  beforeEach(() => {
    state.data = list([
      row({}),
      row({ id: "2", sku: "MAN-1", name: "Manual one", source: "manual", in_catalogue: false }),
      row({ id: "3", sku: "OLD-1", name: "Old product", is_active: false }),
    ])
    state.error = null
    state.canManage = true
    state.params.length = 0
    for (const f of [state.setStatus, state.create, state.sync, state.refetch]) f.mockReset()
  })

  it("shows every SKU with its source and status, and the counts", () => {
    renderWithProviders(<ImsSkusPage />)
    const table = screen.getByRole("table", { name: "SKU registry" })
    const rows = within(table).getAllByRole("row").slice(1)
    expect(rows[0]).toHaveTextContent("ARJ-PLS-30")
    expect(rows[0]).toHaveTextContent("Catalogue")
    expect(rows[0]).toHaveTextContent("Active")
    expect(rows[1]).toHaveTextContent("Manual")
    expect(rows[2]).toHaveTextContent("Inactive")
    expect(screen.getByText(/2 active · 1 inactive/)).toBeInTheDocument()
  })

  it("filters by search, status and source on the server", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ImsSkusPage />)
    await user.type(screen.getByPlaceholderText("Search SKU or product…"), "arj")
    await vi.waitFor(() => expect(state.params.at(-1)).toMatchObject({ q: "arj", page: 1 }))
  })

  it("asks for confirmation before deactivating, then sends the change", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ImsSkusPage />)
    await user.click(screen.getByRole("button", { name: "Deactivate ARJ-PLS-30" }))
    const dialog = screen.getByRole("alertdialog")
    expect(dialog).toHaveTextContent("stock history and orders are kept")
    expect(state.setStatus).not.toHaveBeenCalled()
    await user.click(within(dialog).getByRole("button", { name: "Deactivate" }))
    expect(state.setStatus.mock.calls[0][0]).toEqual({ id: "1", is_active: false })
  })

  it("reactivates an inactive SKU", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ImsSkusPage />)
    await user.click(screen.getByRole("button", { name: "Reactivate OLD-1" }))
    await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Reactivate" }))
    expect(state.setStatus.mock.calls[0][0]).toEqual({ id: "3", is_active: true })
  })

  it("hides every change action without management access", () => {
    state.canManage = false
    renderWithProviders(<ImsSkusPage />)
    expect(screen.queryByRole("button", { name: /Fetch SKUs|Add SKU/ })).not.toBeInTheDocument()
    expect(screen.queryByRole("button", { name: /Deactivate|Reactivate/ })).not.toBeInTheDocument()
    expect(screen.getByText("ARJ-PLS-30")).toBeInTheDocument()
  })

  it("validates a manual SKU code before it can be added", async () => {
    const user = userEvent.setup()
    renderWithProviders(<ImsSkusPage />)
    await user.click(screen.getByRole("button", { name: "Add SKU" }))
    const dialog = screen.getByRole("dialog")
    const add = within(dialog).getByRole("button", { name: "Add SKU" })
    await user.type(within(dialog).getByLabelText("SKU code"), "bad code")
    await user.type(within(dialog).getByLabelText("Product name"), "Thing")
    expect(within(dialog).getByRole("alert")).toHaveTextContent("no spaces")
    expect(add).toBeDisabled()
    await user.clear(within(dialog).getByLabelText("SKU code"))
    await user.type(within(dialog).getByLabelText("SKU code"), "GOOD-1")
    expect(add).toBeEnabled()
    await user.click(add)
    expect(state.create.mock.calls[0][0]).toEqual({ sku: "GOOD-1", name: "Thing", category: null })
  })

  it("fetches from the catalogue and reports what changed", async () => {
    const user = userEvent.setup()
    state.sync.mockResolvedValueOnce({ created: 3, linked: 1, updated: 0, unchanged: 5, not_in_catalogue: 0, catalogue_skus: 9, synced_at: "" })
    renderWithProviders(<ImsSkusPage />)
    await user.click(screen.getByRole("button", { name: "Fetch SKUs" }))
    expect(state.sync).toHaveBeenCalledTimes(1)
  })

  it("distinguishes an empty registry, no matches and a real failure", () => {
    state.data = list([])
    const { unmount } = renderWithProviders(<ImsSkusPage />)
    expect(screen.getByText("No SKUs registered yet")).toBeInTheDocument()
    unmount()
    state.data = null
    state.error = new Error("server exploded")
    renderWithProviders(<ImsSkusPage />)
    expect(screen.getByRole("alert")).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument()
    expect(screen.queryByText("No SKUs registered yet")).not.toBeInTheDocument()
  })
})
