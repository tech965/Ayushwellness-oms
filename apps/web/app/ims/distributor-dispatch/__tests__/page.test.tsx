import { beforeEach, describe, expect, it, vi } from "vitest"
import { screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"

import DistributorDispatchPage from "@/app/ims/distributor-dispatch/page"
import { formProblem, invoiceProblem, istNowLocal } from "@/app/ims/distributor-dispatch/form-utils"
import { renderWithProviders } from "@/test-utils/render-with-providers"
import type { Dispatch } from "@/types/ims-dispatches"

const state = vi.hoisted(() => ({
  canWrite: true,
  params: [] as Record<string, unknown>[],
  pickerProps: [] as Record<string, unknown>[],
  create: vi.fn(),
  attach: vi.fn(),
  exportFn: vi.fn(),
  openInvoice: vi.fn(),
  items: [] as unknown[],
}))

const ARJ = { id: "item-arj", name: "Arjuna Plus 30", sku: "ARJ-PLS-30" }
const SG = { id: "item-sg", name: "Sleep Gummies", sku: "AW-SG-GM-30" }

vi.mock("@/lib/auth-context", () => ({
  useAuth: () => ({ hasPermission: (p: string) => p === "ims.read" || state.canWrite }),
}))
vi.mock("@/components/ims/common", async (original) => {
  const actual = await original<typeof import("@/components/ims/common")>()
  return {
    ...actual,
    // A plain select keeps the test free of Radix portals.
    WarehouseSelect: ({ value, onChange, includeAll }: { value?: string; onChange: (v?: string) => void; includeAll?: boolean }) => (
      <select aria-label={includeAll ? "Filter warehouse" : "Source warehouse"} value={value ?? ""} onChange={(e) => onChange(e.target.value || undefined)}>
        <option value="">—</option>
        <option value="wh-251">Royal Palm (251)</option>
      </select>
    ),
    // The real Stock Overview picker, stubbed to two fixed products.
    ItemPickerDialog: (props: { open: boolean; onPick: (i: unknown, q?: number) => void; onOpenChange: (o: boolean) => void }) => {
      state.pickerProps.push(props as unknown as Record<string, unknown>)
      if (!props.open) return null
      return (
        <div role="dialog" aria-label="Select item">
          <button onClick={() => { props.onPick(ARJ, 40); props.onOpenChange(false) }}>Pick Arjuna</button>
          <button onClick={() => { props.onPick(SG); props.onOpenChange(false) }}>Pick Gummies</button>
        </div>
      )
    },
    useDebounced: <T,>(v: T) => v,
  }
})
vi.mock("@/services/ims", () => ({ newIdempotencyKey: () => Math.random().toString(36).slice(2) + "keykeykey" }))
vi.mock("@/services/ims-dispatches", () => ({
  useDispatches: (p: Record<string, unknown>) => {
    state.params.push(p)
    return { isLoading: false, isError: false, data: { items: state.items, total_items: state.items.length, page: 1, page_size: 25 }, refetch: vi.fn() }
  },
  useDistributors: () => ({ data: [{ name: "Sharma Distributors", source: "dispatch" }] }),
  useCreateDispatch: () => ({ mutate: state.create, isPending: false, error: null }),
  useAttachInvoice: () => ({ mutate: state.attach, isPending: false }),
  openDispatchInvoice: (id: string) => state.openInvoice(id),
  downloadDispatchExport: (p: unknown) => state.exportFn(p),
}))

const dispatch = (over: Partial<Dispatch> = {}): Dispatch => ({
  id: "d1", reference_no: "DDH-20261205-AAAA1111", dispatched_at: "2026-12-05T06:00:00+00:00",
  source_warehouse: { id: "wh-251", code: "251", name: "Royal Palm" }, distributor_name: "Sharma Distributors",
  document_no: "CH-1001", stock_deducted: true, invoice: { filename: "challan.pdf", content_type: "application/pdf", size_bytes: 2048, uploaded_at: null },
  notes: null, created_by: "Komal", created_at: "2026-12-05T06:05:00+00:00", updated_at: null,
  product_count: 2, total_quantity: 52,
  lines: [
    { line_no: 1, item_id: "item-arj", product_name: "Arjuna Plus 30", sku: "ARJ-PLS-30", unit: "Box", quantity: 40 },
    { line_no: 2, item_id: "item-sg", product_name: "Sleep Gummies", sku: "AW-SG-GM-30", unit: "Jar", quantity: 12 },
  ],
  ...over,
})

describe("Direct Distributor Dispatch", () => {
  beforeEach(() => {
    state.canWrite = true
    state.items = [dispatch(), dispatch({ id: "d2", reference_no: "DDH-2", invoice: null, distributor_name: "Gupta Traders" })]
    state.params.length = 0
    state.pickerProps.length = 0
    for (const f of [state.create, state.attach, state.openInvoice]) f.mockReset()
    state.exportFn.mockReset().mockResolvedValue(undefined)
  })

  it("says that saving deducts stock, and marks records saved before that as not deducted", async () => {
    const user = userEvent.setup()
    state.items = [dispatch(), dispatch({ id: "old", reference_no: "DDH-OLD", stock_deducted: false })]
    renderWithProviders(<DistributorDispatchPage />)
    expect(screen.getAllByText(/Deducts stock from the source warehouse/).length).toBeGreaterThan(0)
    expect(screen.queryByText(/Does not change stock/i)).not.toBeInTheDocument()
    const rows = within(screen.getByRole("table", { name: "Distributor history" })).getAllByRole("row")
    expect(rows[1]).not.toHaveTextContent("Stock not deducted")
    expect(rows[2]).toHaveTextContent("Stock not deducted")
    await user.click(screen.getByRole("button", { name: "Details for DDH-OLD" }))
    expect(screen.getByRole("dialog")).toHaveTextContent("stock was not changed")
  })

  it("shows the distributor history with distributor, products, date, invoice and warehouse", async () => {
    const user = userEvent.setup()
    renderWithProviders(<DistributorDispatchPage />)
    expect(screen.getByRole("heading", { name: "Distributor history" })).toBeInTheDocument()
    const row = within(screen.getByRole("table", { name: "Distributor history" })).getAllByRole("row")[1]
    for (const text of ["Sharma Distributors", "Arjuna Plus 30", "× 40", "Sleep Gummies", "52", "CH-1001", "251", "Komal", "5 Dec 2026"]) {
      expect(row).toHaveTextContent(text)
    }
    await user.click(screen.getByRole("button", { name: "View invoice for DDH-20261205-AAAA1111" }))
    expect(state.openInvoice).toHaveBeenCalledWith("d1")
    await user.click(screen.getByRole("button", { name: "Details for DDH-20261205-AAAA1111" }))
    const lines = within(screen.getByRole("dialog")).getByRole("table", { name: "Dispatched products" })
    expect(lines).toHaveTextContent("AW-SG-GM-30")
  })

  it("lets a record without an invoice have one uploaded", async () => {
    const user = userEvent.setup()
    renderWithProviders(<DistributorDispatchPage />)
    const file = new File(["%PDF-1.4"], "late.pdf", { type: "application/pdf" })
    await user.upload(screen.getByLabelText("Upload invoice for DDH-2"), file)
    expect(state.attach.mock.calls[0][0]).toEqual({ id: "d2", invoice: file })
  })

  it("picks products with the Stock Overview selector, uploads the invoice and sends every row", async () => {
    const user = userEvent.setup()
    renderWithProviders(<DistributorDispatchPage />)
    expect(screen.queryByLabelText(/Product name/)).not.toBeInTheDocument() // no typed product names
    await user.selectOptions(screen.getByLabelText("Source warehouse"), "wh-251")
    await user.type(screen.getByLabelText("Distributor"), "Gupta Traders")
    await user.click(screen.getByRole("button", { name: "Search product or SKU…" }))
    expect(state.pickerProps.at(-1)).toMatchObject({ kinds: ["finished"], warehouseId: "wh-251" })
    await user.click(screen.getByRole("button", { name: "Pick Arjuna" }))
    await user.click(screen.getByRole("button", { name: "Add another product" }))
    await user.click(screen.getByRole("button", { name: "Pick Gummies" }))
    expect(screen.getByText("Arjuna Plus 30 (ARJ-PLS-30)")).toBeInTheDocument()
    expect(screen.getByLabelText("Quantity for Arjuna Plus 30")).toHaveValue(40)
    await user.type(screen.getByLabelText("Quantity for Sleep Gummies"), "12")
    expect(screen.queryByLabelText(/Unit for/)).not.toBeInTheDocument() // quantity only
    await user.type(screen.getByLabelText(/Invoice \/ challan number/), "INV-9")
    const file = new File(["%PDF-1.4"], "inv.pdf", { type: "application/pdf" })
    await user.upload(screen.getByLabelText(/Invoice \/ challan document/), file)
    expect(screen.getByText("inv.pdf")).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Save dispatch record" }))
    const { body, invoice } = state.create.mock.calls[0][0]
    expect(invoice).toBe(file)
    expect(body).toMatchObject({
      source_warehouse_id: "wh-251",
      distributor_name: "Gupta Traders",
      document_no: "INV-9",
      lines: [
        { item_id: "item-arj", quantity: 40 },
        { item_id: "item-sg", quantity: 12 },
      ],
    })
    expect(body.dispatched_at).toMatch(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:00\+05:30$/)
  })

  it("removes a picked product and blocks saving with nothing picked", async () => {
    const user = userEvent.setup()
    renderWithProviders(<DistributorDispatchPage />)
    await user.selectOptions(screen.getByLabelText("Source warehouse"), "wh-251")
    await user.type(screen.getByLabelText("Distributor"), "Gupta Traders")
    await user.click(screen.getByRole("button", { name: "Search product or SKU…" }))
    await user.click(screen.getByRole("button", { name: "Pick Arjuna" }))
    await user.click(screen.getByRole("button", { name: "Remove Arjuna Plus 30" }))
    await user.click(screen.getByRole("button", { name: "Save dispatch record" }))
    expect(screen.getByRole("alert")).toHaveTextContent("Add at least one product.")
    expect(state.create).not.toHaveBeenCalled()
  })

  it("sends search and filters to the server and exports with them", async () => {
    const user = userEvent.setup()
    renderWithProviders(<DistributorDispatchPage />)
    await user.type(screen.getByPlaceholderText(/Search distributor/), "tri-100")
    await user.selectOptions(screen.getByLabelText("Filter warehouse"), "wh-251")
    await user.type(screen.getByLabelText("From date"), "2026-12-01")
    expect(state.params.at(-1)).toMatchObject({ q: "tri-100", warehouse_id: "wh-251", date_from: "2026-12-01", page: 1 })
    await user.click(screen.getByRole("button", { name: /Export to Excel/ }))
    expect(state.exportFn).toHaveBeenCalledWith(expect.objectContaining({ q: "tri-100", warehouse_id: "wh-251" }))
  })

  it("hides the form and uploads from read-only users", () => {
    state.canWrite = false
    renderWithProviders(<DistributorDispatchPage />)
    expect(screen.queryByRole("button", { name: "Save dispatch record" })).not.toBeInTheDocument()
    expect(screen.queryByLabelText("Upload invoice for DDH-2")).not.toBeInTheDocument()
    expect(screen.getByRole("button", { name: "View invoice for DDH-20261205-AAAA1111" })).toBeInTheDocument()
  })
})

describe("form checks", () => {
  const row = { key: "k", item: ARJ, quantity: "1" }
  const ok = { dispatchedAt: "2026-12-01T10:00", warehouse: "w", distributor: "D", rows: [row] }
  it("accepts a complete form and names the first problem otherwise", () => {
    expect(formProblem(ok)).toBeNull()
    expect(formProblem({ ...ok, dispatchedAt: "" })).toMatch(/date and time/)
    expect(formProblem({ ...ok, dispatchedAt: "2999-01-01T00:00" })).toMatch(/future/)
    expect(formProblem({ ...ok, distributor: "  " })).toMatch(/distributor/)
    expect(formProblem({ ...ok, rows: [] })).toMatch(/at least one/)
    expect(formProblem({ ...ok, rows: [{ ...row, quantity: "0" }] })).toMatch(/Arjuna Plus 30: quantity/)
    expect(istNowLocal(new Date("2026-12-11T00:00:00Z"))).toBe("2026-12-11T05:30")
  })
  it("checks the invoice file", () => {
    expect(invoiceProblem(null)).toBeNull()
    expect(invoiceProblem(new File(["x"], "a.pdf"))).toBeNull()
    expect(invoiceProblem(new File(["x"], "a.exe"))).toMatch(/PDF, JPG, PNG or WEBP/)
    expect(invoiceProblem(new File([], "a.pdf"))).toMatch(/empty/)
  })
})
