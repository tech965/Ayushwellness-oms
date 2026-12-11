/// <reference types="vitest/globals" />

import { render, screen } from "@testing-library/react"

import { LedgerShipmentCell } from "@/components/ims/common"
import { fmt, parseQty } from "@/lib/ims-utils"
import { imsNav } from "@/lib/ims-nav"

describe("LedgerShipmentCell", () => {
  it("shows order, AWB, courier status and source for a shipment movement", () => {
    render(
      <LedgerShipmentCell
        shipment={{
          shipment_id: "s1", order_id: "o1", order_number: "#1001", awb: "SR123", direction: "outward",
          courier_status: "Out for Delivery", courier_event_at: null, source: "Shiprocket",
        }}
      />,
    )
    const cell = screen.getByLabelText("Shipment details")
    expect(cell).toHaveTextContent("Order #1001")
    expect(cell).toHaveTextContent("AWB SR123")
    expect(cell).toHaveTextContent("Out for Delivery · Source: Shiprocket")
  })

  it("shows a dash for ordinary stock movements", () => {
    render(<LedgerShipmentCell shipment={null} />)
    expect(screen.queryByLabelText("Shipment details")).toBeNull()
    expect(screen.getByText("—")).toBeInTheDocument()
  })
})

describe("IMS helpers", () => {
  it("accepts only positive whole-number quantities", () => {
    expect(parseQty("20")).toBe(20)
    expect(parseQty(" 7 ")).toBe(7)
    expect(parseQty("0")).toBeNull()
    expect(parseQty("-3")).toBeNull()
    expect(parseQty("1.5")).toBeNull()
    expect(parseQty("")).toBeNull()
  })

  it("formats quantities with Indian grouping and a dash for missing values", () => {
    expect(fmt(294000)).toBe("2,94,000")
    expect(fmt(null)).toBe("—")
  })

  it("only links to the trimmed set of IMS routes shown in the sidebar", () => {
    expect(imsNav.map((n) => n.href)).toEqual([
      "/ims",
      "/ims/categories",
      "/ims/warehouses",
      "/ims/stock",
      "/ims/transfers",
      "/ims/shipment-stock",
      "/ims/skus",
      "/ims/delivery-report",
      "/ims/distributor-dispatch",
    ])
  })
})
