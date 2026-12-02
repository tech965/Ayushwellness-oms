import { beforeEach, describe, expect, it, vi } from "vitest"
import { screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"

import StockDeliveredPage from "@/app/ims/delivered/page"
import { renderWithProviders } from "@/test-utils/render-with-providers"

const state = vi.hoisted(() => ({ calls: [] as Record<string, unknown>[], error: null as unknown, sourceStatus: "connected" as string | null, empty: false }))

const row = (over: Record<string, unknown>) => ({
  shipment_id: "s1", order_id: "o1", order_number: "#A1", awb: "AWB1", courier_name: "Delhivery",
  warehouse_code: "402", status: "delivered", status_group: "delivered", shipment_created_at: null,
  dispatch_date: "2026-11-20T05:00:00+00:00", dispatch_date_source: "pickup_scan", expected_delivery_date: null,
  delivered_date: "2026-11-23T05:00:00+00:00", current_location: null, latest_event: null, event_count: 1,
  shipments_for_order: 1, contents_from_order_items: true,
  lines: [{ product_name: "Beauty Gummies", sku: "GM", in_catalogue: true, quantity: 3, order_lines: 2 }],
  dispatched_quantity: 3, ...over,
})

vi.mock("@/services/ims", () => ({
  useDeliveredShipments: (params: Record<string, unknown>) => {
    state.calls.push(params)
    if (state.error) return { isError: true, error: state.error, isLoading: false, refetch: vi.fn() }
    return {
      isError: false, isLoading: false, isFetching: false, refetch: vi.fn(),
      data: {
        items: state.empty ? [] : [
          row({}),
          row({ shipment_id: "s2", awb: "AWB2", order_number: "#S1", status_group: "in_transit", contents_from_order_items: false,
                shipments_for_order: 2, dispatched_quantity: null, delivered_date: null, dispatch_date: null,
                dispatch_date_source: "not_available",
                lines: [{ product_name: "Product C", sku: "C", in_catalogue: false, quantity: 5, order_lines: 1 }] }),
        ],
        total_items: state.empty ? 0 : 60, page: 1, page_size: 25,
        summary: { pending: 1, dispatched: 2, in_transit: 3, out_for_delivery: 4, delivered: 5, ndr: 6, rto: 7, cancelled: 0 },
        tracking_source: state.sourceStatus === null ? null : { status: state.sourceStatus, last_sync_at: null, last_successful_sync_at: null, last_failure_at: null, last_failure_message: "token expired" },
      },
    }
  },
  useDeliveredCouriers: () => ({ data: { items: [{ id: "c1", name: "Delhivery" }] } }),
  useShipmentTimeline: () => ({
    isLoading: false, isError: false,
    data: { shipment_id: "s1", awb: "AWB1", events: [{ status: "Delivered", mapped_status: "delivered", description: "Delivered to customer", location: "Pune", courier_name: null, event_timestamp: "2026-11-23T05:00:00+00:00", source: "shiprocket" }] },
  }),
}))

function httpError(status?: number) {
  // The same shape axios.isAxiosError() recognises (see the settings page test).
  return { isAxiosError: true, message: "failed", response: status ? { status, data: {} } : undefined }
}

describe("Stock Delivered page", () => {
  beforeEach(() => { state.calls.length = 0; state.error = null; state.sourceStatus = "connected"; state.empty = false })

  it("shows one row per AWB, labels quantities based on order items and keeps unknowns honest", () => {
    renderWithProviders(<StockDeliveredPage />)
    const [header, single, split] = screen.getAllByRole("row")
    expect(within(header).getAllByRole("columnheader").map((h) => h.textContent).slice(1)).toEqual(
      ["Order", "Product", "Quantity", "Warehouse", "AWB", "Courier", "Dispatch Date", "Delivery Date", "Status"])
    expect(single).toHaveTextContent("Beauty Gummies")
    expect(single).toHaveTextContent("402")
    expect(single).toHaveTextContent("Based on order items")
    expect(single).not.toHaveTextContent(/verified/i)
    expect(split).not.toHaveTextContent("Based on order items")
    expect(split).toHaveTextContent("Contents unverified")
    expect(split).toHaveTextContent("Unverified")
    expect(split).not.toHaveTextContent("Product C")
    expect(within(split).getAllByText("Not available")).toHaveLength(2)
  })

  it("filters by summary card, search and courier, resetting to page 1", async () => {
    const user = userEvent.setup()
    renderWithProviders(<StockDeliveredPage />)
    await user.click(screen.getByRole("button", { name: /^NDR/ }))
    expect(state.calls.at(-1)).toMatchObject({ status: "ndr", page: 1 })
    await user.click(screen.getByRole("button", { name: /next/i }))
    expect(state.calls.at(-1)?.page).toBe(2)
    await user.type(screen.getByPlaceholderText("Order, product or AWB"), "AWB1")
    expect(state.calls.at(-1)?.page).toBe(1)
  })

  it("expands a shipment to its tracking timeline", async () => {
    const user = userEvent.setup()
    renderWithProviders(<StockDeliveredPage />)
    await user.click(screen.getByRole("button", { name: "Tracking timeline for AWB1" }))
    expect(screen.getByText("Delivered to customer")).toBeInTheDocument()
    expect(screen.getByText(/parcel contents are not separately recorded/)).toBeInTheDocument()
  })

  const errorCases: [number | undefined, string][] = [
    [401, "Your session has expired"],
    [403, "No access"],
    [404, "Stock Delivered is not available on this server"],
    [undefined, "Cannot reach the API server"],
  ]
  for (const [status, title] of errorCases) {
    it(`explains a ${status ?? "network"} error`, () => {
      state.error = httpError(status)
      renderWithProviders(<StockDeliveredPage />)
      expect(screen.getByRole("alert")).toHaveTextContent(title)
    })
  }

  it("warns when Shiprocket tracking sync is failing", () => {
    state.sourceStatus = "error"
    renderWithProviders(<StockDeliveredPage />)
    const alert = screen.getByRole("alert")
    expect(alert).toHaveTextContent("The latest Shiprocket sync or connection check failed")
    expect(alert).toHaveTextContent("Last recorded error: token expired.")
    expect(alert).not.toHaveTextContent("..")
  })

  const unavailableCases: [string | null, string][] = [
    ["disconnected", "The Shiprocket integration is disconnected"],
    ["disabled", "The Shiprocket integration is disabled"],
    [null, "The Shiprocket integration is not set up"],
  ]
  for (const [sourceStatus, reason] of unavailableCases) {
    it(`says tracking is unavailable (${sourceStatus ?? "no integration"}) and still shows stored rows`, () => {
      state.sourceStatus = sourceStatus
      renderWithProviders(<StockDeliveredPage />)
      expect(screen.getByRole("status")).toHaveTextContent(reason)
      expect(screen.getByText("AWB1")).toBeInTheDocument()
    })
  }

  for (const sourceStatus of ["connected", "syncing"]) {
    it(`shows no integration notice when ${sourceStatus}`, () => {
      state.sourceStatus = sourceStatus
      renderWithProviders(<StockDeliveredPage />)
      expect(screen.queryByRole("status")).not.toBeInTheDocument()
      expect(screen.queryByRole("alert")).not.toBeInTheDocument()
    })
  }

  it("separates 'no records' from 'tracking unavailable'", () => {
    state.empty = true
    state.sourceStatus = "disconnected"
    renderWithProviders(<StockDeliveredPage />)
    expect(screen.getByText("No shipment records yet.")).toBeInTheDocument()
    expect(screen.getByText(/does not mean that no shipments exist/)).toBeInTheDocument()
    expect(screen.getByRole("status")).toHaveTextContent("disconnected")
  })

  it("says only that no records are stored when tracking is connected", () => {
    state.empty = true
    renderWithProviders(<StockDeliveredPage />)
    expect(screen.getByText("No shipment records yet.")).toBeInTheDocument()
    expect(screen.getByText(/once their records are stored/)).toBeInTheDocument()
    expect(screen.queryByText(/does not mean/)).not.toBeInTheDocument()
    expect(screen.queryByRole("status")).not.toBeInTheDocument()
  })

  it("blames the filters, not missing records, when a filtered list is empty", async () => {
    state.empty = true
    const user = userEvent.setup()
    renderWithProviders(<StockDeliveredPage />)
    await user.click(screen.getByRole("button", { name: /^NDR/ }))
    expect(screen.getByText("No shipments match these filters.")).toBeInTheDocument()
    expect(screen.queryByText("No shipment records yet.")).not.toBeInTheDocument()
  })
})
