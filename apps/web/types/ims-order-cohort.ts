/** Monthly Order Cohort report: every Shopify order PLACED in an IST month with its current delivery
 * status and product-wise quantities. Mirrors `app/services/ims_order_cohort.py`.
 * Quantities are IMS units (Outer, Bottle, Jar) and are never added across units. */

export type CohortUnit = "Outer" | "Bottle" | "Jar"

/** One order gets exactly one of these. */
export type OrderStatus =
  | "delivered"
  | "partially_delivered"
  | "pending"
  | "processing"
  | "in_transit"
  | "out_for_delivery"
  | "rto"
  | "cancelled"
  | "other"

/** Where a quantity is: a line's ordered quantity splits exactly across these. */
export type Bucket = "delivered" | "pending" | "processing" | "in_transit" | "out_for_delivery" | "rto" | "cancelled" | "other"

export type BucketQuantities = Record<Bucket, number>

export interface CohortSku extends BucketQuantities {
  sku: string
  units_per_pack: number
  packs_ordered: number
  ordered: number
  /** Part of in_transit. */
  delivery_attempted: number
  /** Part of other: Shopify says not delivered, the courier has not confirmed an RTO. */
  unconfirmed_rto: number
  remaining: number
}

export interface CohortProduct extends BucketQuantities {
  name: string
  unit: CohortUnit
  ordered: number
  packs_ordered: number
  delivery_attempted: number
  unconfirmed_rto: number
  remaining: number
  skus: CohortSku[]
}

export interface CohortCategory {
  category: string
  products: CohortProduct[]
}

export interface CohortLine {
  sku: string
  product: string
  mapped: boolean
  unit: CohortUnit | null
  units_per_pack: number | null
  ordered_packs: number
  delivered_packs: number
  remaining_packs: number
  buckets: Partial<Record<Bucket, number>>
  status: OrderStatus
  reason: string | null
  ordered_units?: number
  delivered_units?: number
  remaining_units?: number
}

export interface CohortFulfilment {
  awbs: string[]
  shopify_status: string
  shiprocket_status: string | null
  bucket: Bucket
  sub: string | null
  source: string
  delivered_at: string | null
  created_at: string | null
  items: { line_id: string; sku: string; packs: number }[]
}

export interface CohortOrder {
  order_number: string
  placed_at: string | null
  placed_date: string | null
  status: OrderStatus
  status_label: string
  status_sub: string[]
  status_source: string
  last_update: string | null
  cancelled: boolean
  awbs: string[]
  lines: CohortLine[]
  fulfilments: CohortFulfilment[]
  exceptions: string[]
}

export interface CohortException {
  order_number: string
  sku: string
  product_name: string
  quantity: number
  reason: string
  detail: string
  treatment: string
}

export interface CohortDay extends Record<OrderStatus, number> {
  date: string
  orders: number
}

export interface CohortCoverage {
  fetched: boolean
  covered_from: string | null
  covered_until: string | null
  covers_start: boolean
  /** False when the month reaches the day of the last Shopify fetch. */
  covers_end: boolean
}

export interface OrderCohortReport {
  month: string
  label: string
  filters: {
    q: string | null
    product: string | null
    sku: string | null
    status: OrderStatus | null
    date: string | null
    exception_q: string | null
  }
  boundaries: { start_ist: string; end_ist: string; start_utc: string; end_utc: string }
  generated_at: string
  orders_total: number
  statuses: Record<OrderStatus, number>
  status_sub: {
    /** Orders in transit with a delivery attempt. */
    delivery_attempted: number
    other: Record<string, number>
    rto: Record<string, number>
  }
  unit_totals: Record<CohortUnit, BucketQuantities & { ordered: number }>
  categories: CohortCategory[]
  daily: CohortDay[]
  unmapped: Record<string, number>
  orders: { rows: CohortOrder[]; total: number; page: number; page_size: number }
  exceptions: {
    rows: CohortException[]
    total: number
    reasons: { reason: string; rows: number; quantity: number }[]
  }
  refresh: {
    shopify_orders: string | null
    shopify_products: string | null
    shiprocket_orders: string | null
    shiprocket_tracking: string | null
    coverage: CohortCoverage
    note: string
  }
  shipments_considered: number
}

export interface CohortMonth {
  month: string
  label: string
  orders: number
}

export interface CohortQuery {
  month: string
  q?: string
  product?: string
  sku?: string
  status?: OrderStatus
  date?: string
  exception_q?: string
  page?: number
  page_size?: number
}
