/** Delivered products (from Shopify) and RTO products by IMS category.
 * Quantities are per counting unit (Outer, Bottle, Jar) and never added across
 * units. In the RTO section "packs" are the order's own SKU quantities where
 * there is no conversion. */

export interface UnitQuantity {
  unit: string
  quantity: number
}

export interface SkuPacks {
  sku: string
  label: string | null
  quantity: number
}

/** Packs of one SKU and the counting units they make. */
export interface ConvertedSku {
  sku: string
  label: string | null
  quantity: number
  per_pack: number
  unit: string
  units: number
  basis: string
}

/** One SKU of a delivered product and the units its packs make. */
export interface DeliveredSku {
  sku: string
  units_per_pack: number
  packs: number
  units: number
}

export interface DeliveredProduct {
  name: string
  unit: string
  quantity: number
  skus: DeliveredSku[]
}

/** Something delivered per Shopify that is not in the product quantities. */
export interface DeliveredException {
  order_number: string
  sku: string
  product_name: string
  quantity: number
  reason: string
}

export interface RtoUnit {
  unit: string
  sellable: number
  damaged: number
  missing: number
  /** Courier says delivered back; staff have not received it. */
  awaiting: number
  /** Part of sellable + damaged + missing whose stock is not yet reconciled. */
  unreconciled: number
}

export interface RtoProduct {
  key: string
  name: string
  approved_unit: string | null
  units: RtoUnit[]
  awaiting_converted: ConvertedSku[]
  awaiting_packs: SkuPacks[]
  has_unverified: boolean
}

export interface ExceptionReason {
  code: string
  reason: string
  parcels: number
  packs: number
}

export interface RtoOrder {
  order_number: string | null
  awb: string | null
  status: string
  date: string | null
  items: string
  sellable: number | null
  damaged: number | null
  missing: number | null
  /** What the staff receipt did to stock; null while not received. */
  stock: string | null
  note: string
}

export interface DeliveredProductsReport {
  filters: { date_from: string; date_to: string }
  generated_at: string
  refresh: {
    shiprocket_orders: string | null
    shiprocket_tracking: string | null
    shopify_orders: string | null
    shopify_products: string | null
    shopify_orders_stored: number
  }
  coverage: { fetched: boolean; covers_range: boolean; needed_from: string }
  unknown_skus: { sku: string; name: string | null; quantity: number; rto_quantity: number; registered?: boolean }[]
  /** Deactivated SKUs left out of the RTO order-derived quantities. */
  inactive_skus?: { sku: string; packs: number }[]
  /** Shopify only: a successful fulfilment whose status is Delivered. */
  delivered: {
    source: "Shopify"
    units: UnitQuantity[]
    orders: { delivered: number; fulfillments: number }
    /** Which delivery dates the completed Shopify fetches cover. */
    coverage: {
      fetched: boolean
      covered_from: string | null
      covered_until: string | null
      covers_start: boolean
      /** False when the range reaches the day of the last fetch. */
      covers_end: boolean
    }
    refresh: { shopify_orders: string | null; shopify_orders_stored: number }
    categories: { category: string; units: UnitQuantity[]; products: DeliveredProduct[] }[]
    /** Delivered SKUs outside the product totals, in packs (never converted). */
    other_skus?: { sku: string; name: string; quantity: number; orders: number; status: "inactive" | "registered_no_conversion" | "unregistered" }[]
    exceptions: {
      rows: DeliveredException[]
      total: number
      reasons: { reason: string; rows: number; quantity: number }[]
    }
  }
  rto: {
    units: (RtoUnit & { received: number })[]
    awaiting_packs: number
    categories: { category: string; products: RtoProduct[] }[]
    shipments: {
      parcels: number
      initiated: number
      in_transit: number
      delivered: number
      awaiting_receipt: number
      awaiting_unverified: number
      received: number
      received_unreconciled: number
      matched_to_order: number
      awb_confirmed_in_shopify: number
    }
    receipt_lines: number
    unsplit_returns: number
    exception_reasons: ExceptionReason[]
    orders: RtoOrder[]
    orders_total: number
  }
}
