/**
 * Demo Mode fixture data + network-layer interception.
 *
 * Everything in this file is synthetic: made-up names, phone numbers,
 * addresses, order/payment references. Nothing here is read from, or
 * ever written to, the real backend -- see `createDemoAdapter` at the
 * bottom, wired into `lib/api-client.ts`, which is the actual guarantee.
 *
 * `isDemoModeActive`/`DEMO_SESSION_KEY` have no React dependency on
 * purpose, so `lib/api-client.ts` (a plain module, not a component) can
 * import them without pulling React into the HTTP layer. `lib/
 * demo-context.tsx` imports the same constant back, so both sides agree
 * on one flag.
 */

import type { ApiResponse, PaginatedResponse } from "@/types/api"
import type {
  AnalyticsSummary,
  Breakdowns,
  CourierPerformance,
  OrdersTimeseries,
  RecentActivity,
  ReturnsRefundsSummary,
  TimeseriesInterval,
  TopProduct,
} from "@/types/analytics"
import type {
  CashfreePaymentMethodBreakdown,
  CashfreePaymentOverview,
  CashfreePaymentTrend,
  CashfreeSettlementSummary,
  CashfreeStatus,
} from "@/types/cashfree"
import type { Customer } from "@/types/customer"
import type { Order, OrderDetail } from "@/types/order"
import type { Payment } from "@/types/payment"
import type { Return } from "@/types/return"
import type { RTO } from "@/types/rto"
import type {
  DeliveryPerformance,
  FulfilmentSummary,
  Shipment,
  ShipmentAnalytics,
  ShipmentSummary,
} from "@/types/shipment"
import type { AppSettingsResponse } from "@/types/settings"
import type { TelecallingSummary } from "@/types/telecalling"

// --- Demo-mode flag (no React) ---------------------------------------------

export const DEMO_SESSION_KEY = "oms_demo_mode"

export function isDemoModeActive(): boolean {
  if (typeof window === "undefined") return false
  try {
    return window.sessionStorage.getItem(DEMO_SESSION_KEY) === "1"
  } catch {
    return false
  }
}

// --- Seeded RNG (stable within a browser tab/session) -----------------------

function mulberry32(seed: number) {
  let a = seed
  return function random() {
    a |= 0
    a = (a + 0x6d2b79f5) | 0
    let t = Math.imul(a ^ (a >>> 15), 1 | a)
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}

const rng = mulberry32(20261210)

function pick<T>(items: readonly T[]): T {
  return items[Math.floor(rng() * items.length)]
}

function randomInt(min: number, max: number): number {
  return Math.floor(rng() * (max - min + 1)) + min
}

function pad(n: number, width = 2): string {
  return String(n).padStart(width, "0")
}

function daysAgo(days: number, hour = 10): Date {
  const d = new Date()
  d.setDate(d.getDate() - days)
  d.setHours(hour, randomInt(0, 59), 0, 0)
  return d
}

function money(n: number): string {
  return n.toFixed(2)
}

// --- Fictional reference data ------------------------------------------------

const FIRST_NAMES = [
  "Aarav", "Vihaan", "Ishaan", "Rohan", "Kabir", "Arjun", "Sai", "Dev",
  "Priya", "Ananya", "Diya", "Isha", "Kavya", "Meera", "Neha", "Riya",
  "Sanya", "Tara", "Zoya", "Aditi", "Karan", "Varun", "Nikhil", "Rahul",
]
const LAST_NAMES = [
  "Sharma", "Verma", "Gupta", "Mehta", "Patel", "Iyer", "Nair", "Reddy",
  "Kapoor", "Malhotra", "Chopra", "Joshi", "Desai", "Rao", "Agarwal", "Bose",
]
const CITIES: { city: string; state: string; pin: string }[] = [
  { city: "Mumbai", state: "Maharashtra", pin: "400001" },
  { city: "Pune", state: "Maharashtra", pin: "411001" },
  { city: "Bengaluru", state: "Karnataka", pin: "560001" },
  { city: "Chennai", state: "Tamil Nadu", pin: "600001" },
  { city: "Hyderabad", state: "Telangana", pin: "500001" },
  { city: "Delhi", state: "Delhi", pin: "110001" },
  { city: "Jaipur", state: "Rajasthan", pin: "302001" },
  { city: "Ahmedabad", state: "Gujarat", pin: "380001" },
  { city: "Lucknow", state: "Uttar Pradesh", pin: "226001" },
  { city: "Kolkata", state: "West Bengal", pin: "700001" },
]
const PRODUCTS = [
  { sku: "AYU-ASHW-60CP", title: "Ashwagandha Capsules (60ct)", price: 499 },
  { sku: "AYU-CHYA-500G", title: "Chyawanprash Classic (500g)", price: 349 },
  { sku: "AYU-TRIP-90TB", title: "Triphala Tablets (90ct)", price: 299 },
  { sku: "AYU-NEEM-60CP", title: "Neem Capsules (60ct)", price: 249 },
  { sku: "AYU-GHEE-200ML", title: "A2 Cow Ghee (200ml)", price: 599 },
  { sku: "AYU-HAIR-100ML", title: "Herbal Hair Oil (100ml)", price: 399 },
  { sku: "AYU-IMMU-30CP", title: "Immunity Booster Capsules (30ct)", price: 449 },
  { sku: "AYU-JOIN-60TB", title: "Joint Care Tablets (60ct)", price: 549 },
]
const COURIERS = [
  { id: "demo-courier-blue-dart", name: "Blue Dart" },
  { id: "demo-courier-delhivery", name: "Delhivery" },
  { id: "demo-courier-ecom-express", name: "Ecom Express" },
]
const RETURN_REASONS = ["Wrong item received", "Product damaged in transit", "No longer needed", "Quality not as expected"]
const RTO_REASONS = ["Customer unreachable", "Customer refused delivery", "Incorrect address", "COD amount not ready"]
const TELECALLER_NAMES = ["Pooja Nair", "Rakesh Yadav", "Simran Kaur", "Farhan Ali"]

function fullName(): string {
  return `${pick(FIRST_NAMES)} ${pick(LAST_NAMES)}`
}

function phone(): string {
  return `9${randomInt(100000000, 999999999)}`
}

// --- Base entity generation --------------------------------------------------

const CUSTOMER_COUNT = 42
const ORDER_COUNT = 70

interface DemoCustomer extends Customer {
  _city: { city: string; state: string; pin: string }
}

const CUSTOMERS: DemoCustomer[] = Array.from({ length: CUSTOMER_COUNT }, (_, i) => {
  const name = fullName()
  const [first, ...rest] = name.split(" ")
  const createdAt = daysAgo(randomInt(10, 400))
  const city = pick(CITIES)
  return {
    id: `demo-cust-${pad(i + 1, 3)}`,
    shopify_customer_id: `demo-shopify-cust-${pad(i + 1, 3)}`,
    first_name: first,
    last_name: rest.join(" ") || null,
    full_name: name,
    email: `${first.toLowerCase()}.${(rest.join("") || "demo").toLowerCase()}${i}@example-demo.test`,
    phone: phone(),
    alternate_phone: null,
    is_active: true,
    notes: null,
    source_system: "shopify",
    external_id: `demo-ext-${pad(i + 1, 3)}`,
    last_synced_at: createdAt.toISOString(),
    created_at: createdAt.toISOString(),
    updated_at: createdAt.toISOString(),
    _city: city,
  }
})

const ORDER_STATUSES: Order["status"][] = [
  "pending", "confirmed", "processing", "packed", "shipped", "delivered", "cancelled",
]
const SHIPMENT_STATUSES: Shipment["current_status"][] = [
  "pending", "picked_up", "in_transit", "out_for_delivery", "delivered", "ndr", "rto_initiated", "rto_delivered",
]

interface DemoOrder {
  order: Order
  customer: DemoCustomer
  items: { sku: string; title: string; price: number; qty: number }[]
  paymentType: "cod" | "prepaid"
}

const DEMO_ORDERS: DemoOrder[] = Array.from({ length: ORDER_COUNT }, (_, i) => {
  const customer = pick(CUSTOMERS)
  const createdAt = daysAgo(randomInt(0, 60), randomInt(8, 20))
  const paymentType: "cod" | "prepaid" = rng() < 0.55 ? "cod" : "prepaid"
  const status = pick(ORDER_STATUSES)
  const itemCount = randomInt(1, 3)
  const items = Array.from({ length: itemCount }, () => {
    const product = pick(PRODUCTS)
    return { ...product, qty: randomInt(1, 2) }
  })
  const subtotal = items.reduce((sum, it) => sum + it.price * it.qty, 0)
  const shipping = paymentType === "cod" ? 60 : 0
  const total = subtotal + shipping
  const fulfillmentStatus: Order["fulfillment_status"] =
    status === "delivered" || status === "shipped"
      ? "fulfilled"
      : status === "cancelled"
        ? "unfulfilled"
        : status === "packed"
          ? "partial"
          : "unfulfilled"
  const paymentStatus: Order["payment_status"] =
    paymentType === "prepaid" ? (status === "cancelled" ? "refunded" : "paid") : "pending"
  const isConfirmedByTelecaller = rng() < 0.4
  const confirmingTelecallerName = pick(TELECALLER_NAMES)

  const order: Order = {
    id: `demo-order-${pad(i + 1, 4)}`,
    order_number: `AW-${10000 + i}`,
    shopify_order_id: `demo-shopify-${10000 + i}`,
    customer_id: customer.id,
    order_datetime: createdAt.toISOString(),
    currency: "INR",
    subtotal: money(subtotal),
    discount_amount: money(0),
    tax_amount: money(0),
    shipping_charge: money(shipping),
    total_amount: money(total),
    payment_type: paymentType,
    payment_status: paymentStatus,
    status,
    fulfillment_status: fulfillmentStatus,
    cancellation_status: status === "cancelled" ? "cancelled" : "none",
    notes: null,
    shopify_tags: [],
    shopify_order_note: null,
    shopify_shipment_status: null,
    shipping_address: {
      line1: `${randomInt(1, 200)}, ${pick(["MG Road", "Park Street", "Church Street", "Station Road", "Hill View Lane"])}`,
      line2: null,
      city: customer._city.city,
      state: customer._city.state,
      country: "India",
      pin_code: customer._city.pin,
      contact_name: customer.full_name,
      contact_phone: customer.phone,
      is_default: true,
    },
    billing_address: null,
    source_system: "shopify",
    confirmed_by_telecaller_id: isConfirmedByTelecaller ? "demo-telecaller-1" : null,
    confirmed_at: isConfirmedByTelecaller ? createdAt.toISOString() : null,
    created_at: createdAt.toISOString(),
    updated_at: createdAt.toISOString(),
    customer_name: customer.full_name,
    customer_phone: customer.phone,
    customer_email: customer.email,
    item_summary: items.map((it) => it.title).join(", "),
    total_quantity: items.reduce((sum, it) => sum + it.qty, 0),
    confirmed_by_telecaller_name: isConfirmedByTelecaller ? confirmingTelecallerName : null,
  }
  return { order, customer, items, paymentType }
})

const DEMO_SHIPMENTS: Shipment[] = DEMO_ORDERS.filter(
  (d) => d.order.status === "shipped" || d.order.status === "delivered" || d.order.status === "packed"
).map((d, i) => {
  const courier = pick(COURIERS)
  const status = d.order.status === "delivered" ? "delivered" : pick(SHIPMENT_STATUSES)
  const created = new Date(d.order.order_datetime)
  return {
    id: `demo-shipment-${pad(i + 1, 4)}`,
    order_id: d.order.id,
    shiprocket_shipment_id: `SR${100000 + i}`,
    awb: `AWB${900000000 + i}`,
    courier_id: courier.id,
    current_status: status,
    delay_status: status === "delivered" ? "on_time" : pick(["on_time", "at_risk", "delayed"] as const),
    ndr_status: status === "ndr" ? "Customer not available" : null,
    rto_status: status.startsWith("rto") ? "In transit to warehouse" : null,
    pickup_date: created.toISOString(),
    expected_delivery_date: new Date(created.getTime() + 4 * 86400000).toISOString(),
    actual_delivery_date: status === "delivered" ? new Date(created.getTime() + 3 * 86400000).toISOString() : null,
    current_location: pick(CITIES).city,
    last_tracking_update_at: new Date().toISOString(),
    source_system: "shiprocket",
    shopify_fulfillment_id: `demo-fulfillment-${i}`,
    shopify_sync_status: "synced",
    shopify_sync_error: null,
    shopify_synced_at: created.toISOString(),
    created_at: created.toISOString(),
    updated_at: new Date().toISOString(),
    order_number: d.order.order_number,
    customer_name: d.order.customer_name,
    payment_type: d.order.payment_type,
    confirmed_by_telecaller_name: d.order.confirmed_by_telecaller_name,
    courier_name: courier.name,
  }
})

const DEMO_PAYMENTS: Payment[] = DEMO_ORDERS.map((d, i) => {
  const isPaid = d.paymentType === "prepaid"
  return {
    id: `demo-payment-${pad(i + 1, 4)}`,
    order_id: d.order.id,
    order_number: d.order.order_number,
    customer_name: d.order.customer_name ?? null,
    customer_phone: d.order.customer_phone ?? null,
    customer_email: d.order.customer_email ?? null,
    payment_type: d.order.payment_type,
    status: d.order.payment_status,
    amount: d.order.total_amount,
    currency: "INR",
    provider: isPaid ? "cashfree" : null,
    source_system: "shopify",
    external_id: isPaid ? `demo-cf-order-${i}` : null,
    external_transaction_id: isPaid ? `demo-cf-txn-${i}` : null,
    payment_session_id: null,
    payment_method: isPaid ? pick(["upi", "card", "netbanking"]) : "cod",
    paid_at: isPaid ? d.order.order_datetime : null,
    created_at: d.order.order_datetime,
    updated_at: d.order.order_datetime,
  }
})

const RETURN_COUNT = 9
const DEMO_RETURNS: Return[] = Array.from({ length: RETURN_COUNT }, (_, i) => {
  const d = pick(DEMO_ORDERS)
  const created = daysAgo(randomInt(1, 30))
  const status = pick(["requested", "approved", "in_transit", "received", "completed"] as const)
  return {
    id: `demo-return-${pad(i + 1, 3)}`,
    order_id: d.order.id,
    order_item_id: null,
    customer_id: d.customer.id,
    reason: pick(RETURN_REASONS),
    status,
    quantity: 1,
    requested_at: created.toISOString(),
    approved_at: status !== "requested" ? created.toISOString() : null,
    received_at: status === "received" || status === "completed" ? created.toISOString() : null,
    completed_at: status === "completed" ? created.toISOString() : null,
    notes: null,
    source_system: "shopify",
    created_at: created.toISOString(),
    updated_at: created.toISOString(),
    order_number: d.order.order_number,
    customer_name: d.customer.full_name,
    customer_phone: d.customer.phone,
    product: d.items[0]?.title ?? null,
    order_amount: d.order.total_amount,
    payment_type: d.order.payment_type,
  }
})

const RTO_COUNT = 7
const DEMO_RTOS: RTO[] = Array.from({ length: RTO_COUNT }, (_, i) => {
  const d = pick(DEMO_ORDERS)
  const shipment = pick(DEMO_SHIPMENTS)
  const created = daysAgo(randomInt(1, 30))
  const status = pick(["initiated", "in_transit", "received"] as const)
  return {
    id: `demo-rto-${pad(i + 1, 3)}`,
    shipment_id: shipment.id,
    order_id: d.order.id,
    courier_id: shipment.courier_id,
    reason: pick(RTO_REASONS),
    normalized_reason: pick(RTO_REASONS),
    external_reason: null,
    status,
    initiated_at: created.toISOString(),
    completed_at: status === "received" ? created.toISOString() : null,
    notes: null,
    source_system: "shiprocket",
    created_at: created.toISOString(),
    updated_at: created.toISOString(),
    order_number: d.order.order_number,
    customer_name: d.customer.full_name,
    customer_phone: d.customer.phone,
    product: d.items[0]?.title ?? null,
    order_amount: d.order.total_amount,
    payment_type: d.order.payment_type,
    shipment_status: shipment.current_status,
    awb: shipment.awb,
    courier_name: shipment.courier_name,
  }
})

// --- Pagination helper --------------------------------------------------

function paginate<T>(items: T[], page = 1, pageSize = 20): PaginatedResponse<T> {
  const safePage = Math.max(1, page)
  const safeSize = Math.max(1, Math.min(pageSize || 20, 200))
  const start = (safePage - 1) * safeSize
  const pageItems = items.slice(start, start + safeSize)
  return {
    success: true,
    data: pageItems,
    message: "Demo data",
    meta: {
      page: safePage,
      page_size: safeSize,
      total_items: items.length,
      total_pages: Math.max(1, Math.ceil(items.length / safeSize)),
    },
  }
}

function envelope<T>(data: T): ApiResponse<T> {
  return { success: true, data, message: "Demo data", meta: {} }
}

// --- Analytics builders ---------------------------------------------------

function kpi(current: number, previous: number) {
  return {
    current: String(current),
    previous: String(previous),
    change_pct: previous > 0 ? Number((((current - previous) / previous) * 100).toFixed(1)) : null,
  }
}

function buildAnalyticsSummary(): AnalyticsSummary {
  const delivered = DEMO_SHIPMENTS.filter((s) => s.current_status === "delivered").length
  const inTransit = DEMO_SHIPMENTS.filter((s) => s.current_status === "in_transit").length
  const ofd = DEMO_SHIPMENTS.filter((s) => s.current_status === "out_for_delivery").length
  const ndrCount = DEMO_SHIPMENTS.filter((s) => s.current_status === "ndr").length
  const rtoCount = DEMO_SHIPMENTS.filter((s) => s.current_status.startsWith("rto")).length
  const fulfilled = DEMO_ORDERS.filter((d) => d.order.fulfillment_status === "fulfilled").length
  const unfulfilled = DEMO_ORDERS.length - fulfilled
  const cod = DEMO_ORDERS.filter((d) => d.paymentType === "cod")
  const prepaid = DEMO_ORDERS.filter((d) => d.paymentType === "prepaid")
  const totalRevenue = DEMO_ORDERS.reduce((sum, d) => sum + Number(d.order.total_amount), 0)
  const pendingOrders = DEMO_ORDERS.filter((d) => d.order.status === "pending").length
  return {
    date_from: daysAgo(30).toISOString(),
    date_to: new Date().toISOString(),
    total_orders: kpi(DEMO_ORDERS.length, Math.round(DEMO_ORDERS.length * 0.86)),
    total_revenue: kpi(Math.round(totalRevenue), Math.round(totalRevenue * 0.9)),
    total_customers: kpi(CUSTOMERS.length, Math.round(CUSTOMERS.length * 0.82)),
    repeat_customers: kpi(Math.round(CUSTOMERS.length * 0.28), Math.round(CUSTOMERS.length * 0.24)),
    total_products: kpi(PRODUCTS.length, PRODUCTS.length),
    fulfilled_orders: kpi(fulfilled, Math.round(fulfilled * 0.88)),
    unfulfilled_orders: kpi(unfulfilled, Math.round(unfulfilled * 1.1)),
    cod_orders: kpi(cod.length, Math.round(cod.length * 0.9)),
    prepaid_orders: kpi(prepaid.length, Math.round(prepaid.length * 0.95)),
    pending_orders: kpi(pendingOrders, Math.round(pendingOrders * 1.2)),
    cod_value: kpi(
      Math.round(cod.reduce((s, d) => s + Number(d.order.total_amount), 0)),
      Math.round(cod.reduce((s, d) => s + Number(d.order.total_amount), 0) * 0.9)
    ),
    prepaid_value: kpi(
      Math.round(prepaid.reduce((s, d) => s + Number(d.order.total_amount), 0)),
      Math.round(prepaid.reduce((s, d) => s + Number(d.order.total_amount), 0) * 0.95)
    ),
    delivered_shipments: kpi(delivered, Math.round(delivered * 0.85)),
    in_transit_shipments: kpi(inTransit, Math.round(inTransit * 1.05)),
    out_for_delivery_shipments: kpi(ofd, ofd),
    delayed_shipments: kpi(Math.max(1, Math.round(inTransit * 0.2)), Math.max(1, Math.round(inTransit * 0.15))),
    open_ndr: kpi(ndrCount, Math.round(ndrCount * 1.1)),
    open_rto: kpi(rtoCount, Math.round(rtoCount * 0.9)),
    returns: kpi(DEMO_RETURNS.length, Math.round(DEMO_RETURNS.length * 0.8)),
    refunds: kpi(Math.round(DEMO_RETURNS.length * 0.6), Math.round(DEMO_RETURNS.length * 0.5)),
  }
}

function buildBreakdowns(): Breakdowns {
  function counts<T extends string>(values: T[]): { status: string; count: number }[] {
    const map = new Map<string, number>()
    for (const v of values) map.set(v, (map.get(v) ?? 0) + 1)
    return Array.from(map.entries()).map(([status, count]) => ({ status, count }))
  }
  return {
    order_status: counts(DEMO_ORDERS.map((d) => d.order.status)),
    payment_type: counts(DEMO_ORDERS.map((d) => d.order.payment_type)),
    payment_status: counts(DEMO_ORDERS.map((d) => d.order.payment_status)),
    fulfillment_status: counts(DEMO_ORDERS.map((d) => d.order.fulfillment_status)),
    shipment_status: counts(DEMO_SHIPMENTS.map((s) => s.current_status)),
  }
}

function buildOrdersTimeseries(interval: TimeseriesInterval): OrdersTimeseries {
  const bucketsCount = interval === "hour" ? 24 : interval === "day" ? 14 : interval === "week" ? 8 : 6
  const points = Array.from({ length: bucketsCount }, (_, i) => {
    const bucketDate = daysAgo(bucketsCount - i - 1)
    const orderCount = randomInt(1, 6)
    return {
      bucket: bucketDate.toISOString(),
      order_count: orderCount,
      revenue: money(orderCount * randomInt(300, 700)),
    }
  })
  return { interval, points }
}

function buildTopProducts(): TopProduct[] {
  return PRODUCTS.map((p) => ({
    sku: p.sku,
    title: p.title,
    units_sold: randomInt(20, 220),
    revenue: money(p.price * randomInt(20, 220)),
  })).sort((a, b) => Number(b.revenue) - Number(a.revenue))
}

function buildCourierPerformance(): CourierPerformance[] {
  return COURIERS.map((c) => {
    const shipments = DEMO_SHIPMENTS.filter((s) => s.courier_id === c.id)
    const delivered = shipments.filter((s) => s.current_status === "delivered").length
    const ndrCount = shipments.filter((s) => s.current_status === "ndr").length
    const rtoCount = shipments.filter((s) => s.current_status.startsWith("rto")).length
    const total = Math.max(1, shipments.length)
    return {
      courier_id: c.id,
      name: c.name,
      shipment_count: shipments.length,
      delivered_count: delivered,
      in_transit_count: shipments.filter((s) => s.current_status === "in_transit").length,
      pending_count: shipments.filter((s) => s.current_status === "pending").length,
      ndr_count: ndrCount,
      rto_count: rtoCount,
      delivered_pct: Number(((delivered / total) * 100).toFixed(1)),
      ndr_pct: Number(((ndrCount / total) * 100).toFixed(1)),
      rto_pct: Number(((rtoCount / total) * 100).toFixed(1)),
    }
  })
}

function buildRecentActivity(): RecentActivity {
  return {
    recent_orders: DEMO_ORDERS.slice(0, 6).map((d) => ({
      id: d.order.id,
      order_number: d.order.order_number,
      total_amount: d.order.total_amount,
      status: d.order.status,
      created_at: d.order.created_at,
    })),
    recent_shipments: DEMO_SHIPMENTS.slice(0, 6).map((s) => ({
      id: s.id,
      order_id: s.order_id,
      awb: s.awb,
      current_status: s.current_status,
      updated_at: s.updated_at,
    })),
    recent_ndr_rto: [
      ...DEMO_RTOS.slice(0, 3).map((r) => ({
        id: r.id,
        order_id: r.order_id,
        kind: "rto" as const,
        status: r.status,
        reason: r.reason,
        created_at: r.created_at,
      })),
      ...DEMO_SHIPMENTS.filter((s) => s.current_status === "ndr")
        .slice(0, 3)
        .map((s) => ({
          id: `demo-ndr-${s.id}`,
          order_id: s.order_id,
          kind: "ndr" as const,
          status: "open",
          reason: s.ndr_status,
          created_at: s.updated_at,
        })),
    ],
    recent_payments: DEMO_PAYMENTS.slice(0, 6).map((p) => ({
      id: p.id,
      order_id: p.order_id,
      amount: p.amount,
      status: p.status,
      created_at: p.created_at,
    })),
  }
}

function buildReturnsRefundsSummary(): ReturnsRefundsSummary {
  const completed = DEMO_RETURNS.filter((r) => r.status === "completed").length
  const pending = DEMO_RETURNS.length - completed
  return {
    returns: {
      total_returns: DEMO_RETURNS.length,
      pending_returns: pending,
      completed_returns: completed,
      return_rate_pct: Number(((DEMO_RETURNS.length / DEMO_ORDERS.length) * 100).toFixed(1)),
    },
    refunds: {
      total_refunds: completed,
      total_refund_amount: money(completed * 420),
      pending_refunds: Math.max(0, pending - 2),
      completed_refunds: completed,
    },
  }
}

function buildSettings(): AppSettingsResponse {
  return {
    settings: {
      general: {
        organization_name: "AyushWellness (Demo)",
        oms_display_name: "AyushWellness OMS",
        default_timezone: "Asia/Kolkata",
        currency: "INR",
        date_format: "DD MMM YYYY",
        default_page_size: 20,
      },
      orders: {
        default_order_status: "pending",
        auto_refresh_interval_seconds: 0,
        default_sort_field: "order_datetime",
        default_sort_direction: "desc",
      },
      notifications: {
        email_order_notifications: true,
        email_shipment_notifications: true,
        email_return_refund_notifications: true,
      },
      shipping: { default_courier_id: COURIERS[0].id, tracking_refresh_interval_minutes: 30 },
      dashboard: {
        default_date_range: "last_30_days",
        default_chart_interval: "day",
        refresh_interval_seconds: 0,
      },
      security: { session_timeout_minutes: 60 },
      appearance: { table_density: "comfortable" },
      inventory: { low_stock_threshold: 10 },
    },
    updated_at: new Date().toISOString(),
    updated_by_email: null,
  }
}

function buildPaymentOverview(): CashfreePaymentOverview {
  const prepaidPayments = DEMO_PAYMENTS.filter((p) => p.payment_type === "prepaid")
  const paid = prepaidPayments.filter((p) => p.status === "paid")
  const pending = prepaidPayments.filter((p) => p.status === "pending")
  const failed = prepaidPayments.filter((p) => p.status === "failed")
  const refunded = prepaidPayments.filter((p) => p.status === "refunded")
  const totalAmount = prepaidPayments.reduce((s, p) => s + Number(p.amount), 0)
  return {
    date_from: daysAgo(30).toISOString(),
    date_to: new Date().toISOString(),
    total_payments: kpi(prepaidPayments.length, Math.round(prepaidPayments.length * 0.9)),
    paid_payments: kpi(paid.length, Math.round(paid.length * 0.9)),
    pending_payments: kpi(pending.length, pending.length),
    failed_payments: kpi(failed.length, failed.length),
    refunded_payments: kpi(refunded.length, refunded.length),
    total_amount: kpi(Math.round(totalAmount), Math.round(totalAmount * 0.9)),
    pending_amount: kpi(
      Math.round(pending.reduce((s, p) => s + Number(p.amount), 0)),
      Math.round(pending.reduce((s, p) => s + Number(p.amount), 0))
    ),
    status_breakdown: [
      { status: "paid", count: paid.length },
      { status: "pending", count: pending.length },
      { status: "failed", count: failed.length },
      { status: "refunded", count: refunded.length },
    ],
  }
}

function buildPaymentTrend(interval: TimeseriesInterval): CashfreePaymentTrend {
  const n = interval === "hour" ? 24 : interval === "day" ? 14 : interval === "week" ? 8 : 6
  return {
    interval,
    points: Array.from({ length: n }, (_, i) => {
      const total = randomInt(2, 10)
      const paid = randomInt(1, total)
      return {
        bucket: daysAgo(n - i - 1).toISOString(),
        total_count: total,
        total_amount: money(total * 450),
        paid_count: paid,
        paid_amount: money(paid * 450),
        pending_count: total - paid,
        failed_count: randomInt(0, 1),
      }
    }),
  }
}

function buildPaymentMethodBreakdown(): CashfreePaymentMethodBreakdown {
  return {
    items: [
      { payment_method: "upi", count: 38, amount: money(38 * 460) },
      { payment_method: "card", count: 21, amount: money(21 * 520) },
      { payment_method: "netbanking", count: 9, amount: money(9 * 480) },
    ],
  }
}

function buildCashfreeStatus(): CashfreeStatus {
  return {
    configured: true,
    environment: "sandbox",
    api_url: "https://sandbox.cashfree.com",
    api_version: "2026-01-01",
  }
}

function buildSettlementSummary(): CashfreeSettlementSummary {
  return {
    unsettled_amount: money(18650),
    upcoming_settlement_amount: money(9200),
    upcoming_settlement_status: "scheduled",
    last_settled_amount: money(15400),
    last_settled_date: daysAgo(2).toISOString(),
    last_settlement_utr: "UTR2026DEMO001",
    last_settlement_status: "settled",
    history: Array.from({ length: 5 }, (_, i) => ({
      cf_settlement_id: `demo-settlement-${i}`,
      status: "settled",
      settlement_utr: `UTR2026DEMO${pad(i)}`,
      settlement_processed_on: daysAgo(i * 2).toISOString(),
      payment_amount: money(randomInt(8000, 16000)),
      amount_settled: money(randomInt(7800, 15800)),
    })),
  }
}

function buildShipmentSummary(): ShipmentSummary {
  const byStatus = (status: Shipment["current_status"]) =>
    DEMO_SHIPMENTS.filter((s) => s.current_status === status).length
  return {
    confirmed_awaiting_shipment: DEMO_ORDERS.filter((d) => d.order.confirmed_at && !d.order.shopify_shipment_status)
      .length,
    total_shipments: DEMO_SHIPMENTS.length,
    pending: byStatus("pending"),
    picked_up: byStatus("picked_up"),
    in_transit: byStatus("in_transit"),
    out_for_delivery: byStatus("out_for_delivery"),
    delivered: byStatus("delivered"),
    ndr: byStatus("ndr"),
    rto: byStatus("rto_initiated") + byStatus("rto_delivered"),
    cancelled: 0,
    cod: DEMO_SHIPMENTS.filter((s) => s.payment_type === "cod").length,
    prepaid: DEMO_SHIPMENTS.filter((s) => s.payment_type === "prepaid").length,
    todays_shipments: randomInt(2, 8),
  }
}

function buildShipmentAnalytics(): ShipmentAnalytics {
  const statusBreakdown = (
    ["pending", "picked_up", "in_transit", "out_for_delivery", "delivered", "ndr", "rto_initiated", "rto_delivered"] as const
  ).map((status) => ({
    status,
    count: DEMO_SHIPMENTS.filter((s) => s.current_status === status).length,
  }))
  const delivered = statusBreakdown.find((s) => s.status === "delivered")?.count ?? 0
  return {
    status_breakdown: statusBreakdown,
    confirmation_to_shipment_rate: 78.4,
    daily_trend: Array.from({ length: 14 }, (_, i) => ({
      date: daysAgo(13 - i).toISOString().slice(0, 10),
      created: randomInt(1, 6),
      delivered: randomInt(0, 5),
    })),
    telecaller_stats: TELECALLER_NAMES.map((name, i) => ({
      telecaller_id: `demo-telecaller-${i + 1}`,
      telecaller_name: name,
      confirmed: randomInt(10, 40),
      shipped: randomInt(8, 35),
      delivered: randomInt(5, Math.max(6, delivered)),
      ndr: randomInt(0, 4),
      rto: randomInt(0, 3),
    })),
  }
}

function buildFulfilmentSummary(): FulfilmentSummary {
  return {
    avg_fulfilment_days: 1.4,
    fulfilled_order_count: DEMO_ORDERS.filter((d) => d.order.fulfillment_status === "fulfilled").length,
    missing_pickup_timestamp_count: 2,
    pending_fulfilment_count: DEMO_ORDERS.filter((d) => d.order.fulfillment_status === "unfulfilled").length,
    pending_over_24h_count: 4,
    pending_over_48h_count: 1,
    team_warehouse_breakdown: [],
    team_warehouse_attribution_available: false,
    team_warehouse_attribution_note: "Demo mode: warehouse attribution is not simulated.",
  }
}

function buildDeliveryPerformance(): DeliveryPerformance {
  const delivered = DEMO_SHIPMENTS.filter((s) => s.current_status === "delivered")
  return {
    overall_avg_delivery_days: 3.2,
    delivered_order_count: delivered.length,
    missing_timestamp_count: 0,
    by_courier: COURIERS.map((c) => ({
      courier_id: c.id,
      courier_name: c.name,
      avg_delivery_days: Number((2.5 + rng() * 2).toFixed(1)),
      delivered_order_count: delivered.filter((s) => s.courier_id === c.id).length,
    })),
    by_zone: CITIES.slice(0, 5).map((c) => ({
      zone: c.state,
      avg_delivery_days: Number((2.5 + rng() * 2).toFixed(1)),
      delivered_order_count: randomInt(3, 15),
    })),
    zone_is_state_based: true,
    unmapped_zone_order_count: 0,
    cod_avg_delivery_days: 3.6,
    cod_delivered_order_count: delivered.filter((s) => s.payment_type === "cod").length,
    prepaid_avg_delivery_days: 2.8,
    prepaid_delivered_order_count: delivered.filter((s) => s.payment_type === "prepaid").length,
  }
}

function buildShipmentStaffPerformance() {
  return TELECALLER_NAMES.map((name, i) => ({
    shipment_staff_id: `demo-shipment-staff-${i + 1}`,
    shipment_staff_name: `${name.split(" ")[0]} (Shipmentor)`,
    telecaller_count: randomInt(1, 3),
    confirmed: randomInt(10, 40),
    shipped: randomInt(8, 35),
    delivered: randomInt(5, 30),
    ndr: randomInt(0, 4),
    rto: randomInt(0, 3),
  }))
}

function buildTelecallerPerformance() {
  return TELECALLER_NAMES.map((name, i) => {
    const assigned = randomInt(15, 45)
    const called = randomInt(10, assigned)
    const connected = randomInt(5, called)
    const confirmed = randomInt(2, connected)
    return {
      telecaller_id: `demo-telecaller-${i + 1}`,
      telecaller_name: name,
      assigned,
      called,
      pending: assigned - called,
      connected,
      interested: randomInt(2, connected),
      follow_ups: randomInt(1, 10),
      confirmed,
      not_interested: randomInt(1, 6),
      conversion_rate: Number(((confirmed / assigned) * 100).toFixed(1)),
      orders_confirmed: confirmed,
      shipped: randomInt(0, confirmed),
      delivered: randomInt(0, confirmed),
    }
  })
}

function buildTelecallingSummary(): TelecallingSummary {
  const codOrders = DEMO_ORDERS.filter((d) => d.paymentType === "cod")
  return {
    total_leads: DEMO_ORDERS.length,
    unassigned_leads: randomInt(3, 10),
    assigned: DEMO_ORDERS.filter((d) => d.order.confirmed_by_telecaller_id).length,
    pending: DEMO_ORDERS.filter((d) => d.order.status === "pending").length,
    called: randomInt(20, 50),
    connected: randomInt(10, 35),
    follow_ups_today: randomInt(2, 12),
    confirmed: DEMO_ORDERS.filter((d) => d.order.confirmed_at).length,
    not_interested: randomInt(2, 8),
    abandoned_checkouts: randomInt(5, 20),
    cod_unfulfilled: codOrders.filter((d) => d.order.fulfillment_status === "unfulfilled").length,
    cod_fulfilled: codOrders.filter((d) => d.order.fulfillment_status === "fulfilled").length,
    prepaid: DEMO_ORDERS.filter((d) => d.paymentType === "prepaid").length,
  }
}

function orderDetail(d: DemoOrder): OrderDetail {
  return {
    ...d.order,
    items: d.items.map((it, idx) => ({
      id: `${d.order.id}-item-${idx}`,
      order_id: d.order.id,
      product_variant_id: null,
      sku: it.sku,
      product_name: it.title,
      quantity: it.qty,
      unit_price: money(it.price),
      discount_amount: money(0),
      tax_amount: money(0),
      total_amount: money(it.price * it.qty),
      available_quantity: randomInt(5, 100),
    })),
    customer: d.customer,
    confirmed_by_telecaller_name: d.order.confirmed_by_telecaller_name ?? null,
  }
}

// --- Path matching / routing ----------------------------------------------

type Handler = (ctx: { params: Record<string, unknown>; match: RegExpMatchArray; data: unknown }) => unknown

interface Route {
  method: string
  pattern: RegExp
  handler: Handler
}

function route(method: string, path: string, handler: Handler): Route {
  // Turn "/orders/:id" into a regex, matching an optional leading slash
  // and ignoring query strings (axios keeps those in `config.params`,
  // never appended to `config.url` for a GET made via `apiClient.get(url,
  // { params })`, which is how every service file in this app calls it).
  const pattern = new RegExp(
    "^" + path.replace(/:[a-zA-Z]+/g, "([^/]+)").replace(/\//g, "\\/") + "\\/?$"
  )
  return { method: method.toUpperCase(), pattern, handler }
}

const ROUTES: Route[] = [
  route("GET", "/settings", () => envelope(buildSettings())),
  route("GET", "/analytics/live/status", () => envelope({ live_mode: false })),
  route("GET", "/analytics/summary", () => envelope(buildAnalyticsSummary())),
  route("GET", "/analytics/breakdowns", () => envelope(buildBreakdowns())),
  route("GET", "/analytics/orders-timeseries", ({ params }) =>
    envelope(buildOrdersTimeseries((params.interval as TimeseriesInterval) ?? "day"))
  ),
  route("GET", "/analytics/top-products", () => envelope(buildTopProducts())),
  route("GET", "/analytics/couriers", () => envelope(buildCourierPerformance())),
  route("GET", "/analytics/recent-activity", () => envelope(buildRecentActivity())),
  route("GET", "/analytics/returns-refunds", () => envelope(buildReturnsRefundsSummary())),

  route("GET", "/orders", ({ params }) =>
    paginate(
      DEMO_ORDERS.map((d) => d.order),
      Number(params.page) || 1,
      Number(params.page_size) || 20
    )
  ),
  route("GET", "/orders/breakdown", () => envelope(buildAnalyticsSummary())),
  route("GET", "/orders/:id", ({ match }) => {
    const found = DEMO_ORDERS.find((d) => d.order.id === match[1])
    return envelope(found ? orderDetail(found) : null)
  }),
  route("GET", "/orders/:id/events", () => envelope([])),

  route("GET", "/customers", ({ params }) =>
    paginate(CUSTOMERS, Number(params.page) || 1, Number(params.page_size) || 20)
  ),
  route("GET", "/customers/repeat", ({ params }) =>
    paginate(
      CUSTOMERS.slice(0, 12).map((c) => ({
        customer_id: c.id,
        customer_name: c.full_name,
        phone: c.phone,
        order_count: randomInt(2, 6),
        order_numbers: ["AW-10001", "AW-10002"],
        latest_order_at: new Date().toISOString(),
        latest_order_status: "delivered",
        latest_payment_status: "paid",
        total_order_value: money(randomInt(1000, 5000)),
      })),
      Number(params.page) || 1,
      Number(params.page_size) || 20
    )
  ),
  route("GET", "/customers/:id/summary", ({ match }) => {
    const c = CUSTOMERS.find((cc) => cc.id === match[1])
    const orders = DEMO_ORDERS.filter((d) => d.customer.id === c?.id)
    return envelope({
      customer_id: match[1],
      total_orders: orders.length,
      total_spent: money(orders.reduce((s, d) => s + Number(d.order.total_amount), 0)),
      delivered_orders: orders.filter((d) => d.order.status === "delivered").length,
      cancelled_orders: orders.filter((d) => d.order.status === "cancelled").length,
      rto_orders: 0,
      average_order_value: money(orders.length ? orders.reduce((s, d) => s + Number(d.order.total_amount), 0) / orders.length : 0),
      last_order_at: orders[0]?.order.created_at ?? null,
    })
  }),
  route("GET", "/customers/:id/orders", ({ match, params }) =>
    paginate(
      DEMO_ORDERS.filter((d) => d.customer.id === match[1]).map((d) => d.order),
      Number(params.page) || 1,
      Number(params.page_size) || 20
    )
  ),
  route("GET", "/customers/:id", ({ match }) => envelope(CUSTOMERS.find((c) => c.id === match[1]) ?? null)),

  route("GET", "/payments/analytics/overview", () => envelope(buildPaymentOverview())),
  route("GET", "/payments/analytics/trend", ({ params }) =>
    envelope(buildPaymentTrend((params.interval as TimeseriesInterval) ?? "day"))
  ),
  route("GET", "/payments/analytics/method-breakdown", () => envelope(buildPaymentMethodBreakdown())),
  route("GET", "/payments/cashfree/status", () => envelope(buildCashfreeStatus())),
  route("GET", "/payments/cashfree/analytics/settlements", () => envelope(buildSettlementSummary())),
  route("GET", "/payments/:id", ({ match }) => {
    const p = DEMO_PAYMENTS.find((pp) => pp.id === match[1])
    return envelope(p ? { ...p, transactions: [] } : null)
  }),
  route("GET", "/payments", ({ params }) =>
    paginate(DEMO_PAYMENTS, Number(params.page) || 1, Number(params.page_size) || 20)
  ),

  route("GET", "/shipments/summary", () => envelope(buildShipmentSummary())),
  route("GET", "/shipments/analytics", () => envelope(buildShipmentAnalytics())),
  route("GET", "/shipments/fulfilment-performance", () => envelope(buildFulfilmentSummary())),
  route("GET", "/shipments/delivery-performance", () => envelope(buildDeliveryPerformance())),
  route("GET", "/shipments/:id/events", () => envelope([])),
  route("GET", "/shipments/:id", ({ match }) => envelope(DEMO_SHIPMENTS.find((s) => s.id === match[1]) ?? null)),
  route("GET", "/shipments", ({ params }) =>
    paginate(DEMO_SHIPMENTS, Number(params.page) || 1, Number(params.page_size) || 20)
  ),

  route("GET", "/shipment-staff/admin/performance", () => envelope(buildShipmentStaffPerformance())),
  route("GET", "/shipment-staff/summary", () => envelope(buildShipmentSummary())),
  route("GET", "/shipment-staff/analytics", () => envelope(buildShipmentAnalytics())),
  route("GET", "/shipment-staff/ndr", ({ params }) =>
    paginate(
      DEMO_SHIPMENTS.filter((s) => s.current_status === "ndr"),
      Number(params.page) || 1,
      Number(params.page_size) || 20
    )
  ),
  route("GET", "/shipment-staff/rto", ({ params }) =>
    paginate(DEMO_RTOS, Number(params.page) || 1, Number(params.page_size) || 20)
  ),
  route("GET", "/shipment-staff/shipments", ({ params }) =>
    paginate(DEMO_SHIPMENTS, Number(params.page) || 1, Number(params.page_size) || 20)
  ),
  route("GET", "/shipment-staff/orders", ({ params }) =>
    paginate(
      DEMO_ORDERS.filter((d) => d.order.confirmed_by_telecaller_id).map((d) => ({
        order_id: d.order.id,
        order_number: d.order.order_number,
        customer_name: d.customer.full_name,
        customer_phone: d.customer.phone,
        item_summary: d.order.item_summary,
        sku_summary: d.items.map((it) => it.sku).join(", "),
        total_quantity: d.order.total_quantity,
        total_amount: d.order.total_amount,
        payment_type: d.order.payment_type,
        payment_status: d.order.payment_status,
        confirmed_at: d.order.confirmed_at,
        confirmed_by_telecaller_id: d.order.confirmed_by_telecaller_id,
        confirmed_by_telecaller_name: d.order.confirmed_by_telecaller_name,
        shipment_id: null,
        shipment_status: null,
        shopify_sync_status: null,
        awb: null,
        courier_name: null,
        shiprocket_order_id: null,
        shipping_address_validation_status: "valid",
        shipping_address_validation_score: 90,
        shipping_address_validation_reason: null,
      })),
      Number(params.page) || 1,
      Number(params.page_size) || 20
    )
  ),

  route("GET", "/returns", ({ params }) =>
    paginate(DEMO_RETURNS, Number(params.page) || 1, Number(params.page_size) || 20)
  ),
  route("GET", "/rto", ({ params }) => paginate(DEMO_RTOS, Number(params.page) || 1, Number(params.page_size) || 20)),

  route("GET", "/telecaller/summary", () => envelope(buildTelecallingSummary())),
  route("GET", "/team/summary", () => envelope(buildTelecallingSummary())),
  route("GET", "/team/telecallers", () => envelope(buildTelecallerPerformance())),
  route("GET", "/telecaller/orders", ({ params }) =>
    paginate(
      DEMO_ORDERS.filter((d) => d.order.confirmed_by_telecaller_id || d.order.status === "pending").map(
        (d) => d.order
      ),
      Number(params.page) || 1,
      Number(params.page_size) || 20
    )
  ),

  route("GET", "/fulfillment/orders", ({ params }) =>
    paginate(
      DEMO_ORDERS.filter((d) => d.order.confirmed_by_telecaller_id).map((d) => d.order),
      Number(params.page) || 1,
      Number(params.page_size) || 20
    )
  ),
]

// --- Export download fallback ----------------------------------------------

function isExportPath(path: string): boolean {
  return /\/export\/?$/.test(path)
}

// --- Generic fallback -------------------------------------------------------

/** A trailing path segment that looks like an id (uuid-ish, numeric, or
 * our own `demo-xxx` ids) -- used only to guess whether an unmatched GET
 * is a single-resource read (`{}` fallback) or a list (`[]` fallback).
 */
const ID_SEGMENT = /^[a-z0-9-]{6,}$/i

function genericFallback(method: string, path: string): unknown {
  if (method === "GET") {
    const segments = path.split("/").filter(Boolean)
    const last = segments[segments.length - 1]
    const looksLikeSingleResource = Boolean(last && ID_SEGMENT.test(last) && segments.length > 1)
    if (looksLikeSingleResource) return envelope(null)
    return paginate([])
  }
  // Mutations are never forwarded anywhere real -- always acknowledged
  // as a harmless no-op so demo UI flows (confirm/update/delete buttons)
  // don't dead-end on an error toast.
  return envelope({ demo: true, message: "Demo mode: this action is simulated and was not sent anywhere." })
}

// --- Adapter -----------------------------------------------------------------

export interface DemoAxiosLikeConfig {
  method?: string
  url?: string
  params?: Record<string, unknown>
  responseType?: string
}

export interface DemoAxiosLikeResponse {
  data: unknown
  status: number
  statusText: string
  headers: Record<string, string>
  config: DemoAxiosLikeConfig
}

/** Resolves one demo response for a given method/path/params -- the pure
 * function `createDemoAdapter` wraps with axios's response envelope.
 * Exported mainly so it's independently testable.
 */
export function resolveDemoFixture(
  method: string,
  path: string,
  params: Record<string, unknown>
): unknown {
  const normalizedMethod = method.toUpperCase()
  const normalizedPath = path.split("?")[0]
  for (const r of ROUTES) {
    if (r.method !== normalizedMethod) continue
    const match = normalizedPath.match(r.pattern)
    if (match) return r.handler({ params, match, data: undefined })
  }
  if (isExportPath(normalizedPath)) {
    return "Demo mode: exports are simulated. No file is generated against real data."
  }
  return genericFallback(normalizedMethod, normalizedPath)
}

/** Simulated latency so demo screens don't flash instantly -- cheap and
 * makes loading skeletons feel real. Short enough to never feel slow.
 */
const DEMO_LATENCY_MS = 220

/**
 * Builds an axios `adapter` function (see `lib/api-client.ts`) that never
 * calls the real network adapter when demo mode is active. This is the
 * actual safety guarantee, not UI-level filtering: axios resolves
 * `config.adapter` (if a request interceptor set one) BEFORE it ever
 * looks at `defaults.adapter` (the real XHR/fetch/http adapter) -- see
 * `adapters.getAdapter` in axios's `dispatchRequest`. Setting
 * `config.adapter` to this function in a request interceptor means the
 * real adapter is never even resolved, let alone invoked, for that
 * request.
 */
export function createDemoAdapter() {
  return async (config: DemoAxiosLikeConfig): Promise<DemoAxiosLikeResponse> => {
    await new Promise((resolve) => setTimeout(resolve, DEMO_LATENCY_MS))
    const method = config.method ?? "get"
    const path = config.url ?? ""
    const params = config.params ?? {}
    const data = resolveDemoFixture(method, path, params)
    const headers: Record<string, string> = {}
    if (isExportPath(path)) headers["x-export-incomplete"] = "false"
    return {
      data,
      status: 200,
      statusText: "OK",
      headers,
      config,
    }
  }
}
