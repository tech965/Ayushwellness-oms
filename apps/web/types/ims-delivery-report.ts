/** Delivered & RTO Report (warehouse 402). Quantities are per approved counting unit. */

export interface DeliveryQuantities {
  delivered: number
  /** Part of `delivered` with no warehouse 402 deduction recorded. */
  delivered_no_deduction: number
  rto_sellable: number
  rto_damaged: number
  rto_missing: number
  /** sellable + damaged */
  rto_received: number
  /** delivered - rto_received */
  net_delivered: number
  /** Courier RTO Delivered, not yet received by staff. Never counted. */
  awaiting_receipt: number
}

/** Packs are units sold of one SKU. Returns are counted in stock units, so
 * returned packs are not recorded. Never add packs across SKUs or products. */
export interface DeliveryPack {
  sku: string
  /** Stock units per pack, as applied at deduction (several if it changed). */
  units_per_pack: number[]
  delivered_packs: number
  awaiting_packs: number
  /** The same packs are listed under every product of the kit. */
  kit_component: boolean
}

/** A parent product: the sum of its SKU rows in one counting unit. */
export interface DeliveryProductRow extends DeliveryQuantities {
  key: string
  product_key: string
  product: string
  unit: string
  skus: string[]
  packs: DeliveryPack[]
  kit_component: boolean
  /** Includes a return that cannot be split between its SKUs. */
  unsplit_returns: boolean
  warehouse_code: string
}

/** One SKU's share of one parent product. */
export interface DeliveryRow extends DeliveryQuantities {
  key: string
  product_key: string
  sku: string
  /** False when a partial return covers several SKUs and cannot be split. */
  sku_attributed: boolean
  product: string
  unit: string
  units_per_pack: number[]
  delivered_packs: number | null
  awaiting_packs: number | null
  kit_component: boolean
  warehouse_code: string
}

export interface DeliveryIncomplete {
  event: "delivered" | "courier_rto"
  code: string
  label: string
  shipments: number
  /** Packs on the courier's order lines (0 when not known per parcel). */
  packs: number
}

/** One parcel whose contents could not be verified. */
export interface DeliveryException {
  event: "delivered" | "courier_rto"
  code: string
  label: string
  date: string
  awb: string | null
  order_number: string | null
  contents: string
}

/** The courier's own order lines in packs, verified or not. Not stock figures. */
export interface CourierSku {
  sku: string
  product: string
  approved_conversion: boolean
  delivered_packs: number
  verified_delivered_packs: number
  rto_delivered_packs: number
  rto_in_progress_packs: number
  cancelled_packs: number
}

export interface CourierData {
  coverage: {
    fetched: boolean
    spans: { from: string; to: string }[]
    covers_range: boolean
    needed_from: string
    pages: number
    orders: number
    incomplete_windows: number
    last_fetched_at: string | null
  }
  parcels: {
    delivered: number
    rto_delivered: number
    rto_in_progress: number
    cancelled: number
    from_courier_snapshot: number
    split_orders_without_pack_counts: number
  }
  matched: { delivered: number; rto_delivered: number; unmatched_awbs: number }
  tracking: { checked: number; pending: number }
  date_sources: Record<string, number>
  date_disagreements: number
  skus: CourierSku[]
  skus_without_conversion: number
  daily: { date: string; delivered: number; rto_delivered: number }[]
}

export interface DeliveryReconciliationRow {
  product: string
  skus: string
  unit: string
  delivered: number
  delivered_without_deduction: number
  ledger_delivered_deductions: number
  delivered_difference: number
  rto_sellable: number
  ledger_rto_restorations: number
  rto_difference: number
  ledger_deducted_in_range: number
  ledger_restored_in_range: number
  matched: boolean
}

export interface DeliveryReport {
  filters: { date_from: string; date_to: string }
  generated_at: string
  warehouse: { code: string; name: string | null; available: boolean }
  automation: { active: boolean; start_at: string | null }
  units: (DeliveryQuantities & { unit: string })[]
  products: DeliveryProductRow[]
  rows: DeliveryRow[]
  daily: (DeliveryQuantities & { date: string; unit: string })[]
  monthly: (DeliveryQuantities & { month: string; unit: string })[]
  shipments: {
    delivered_counted: number
    delivered_with_deduction: number
    delivered_without_deduction: number
    delivered_incomplete: number
    rto_received: number
    courier_rto_delivered: number
    awaiting_receipt: number
    courier_rto_incomplete: number
  }
  incomplete: DeliveryIncomplete[]
  exceptions: DeliveryException[]
  exceptions_total: number
  courier: CourierData
  warnings: {
    delivered_undated: number
    rto_delivered_undated: number
    delivered_dated_by_arrival: number
    delivered_and_returned: number
    unattributed_returns: number
  }
  reconciliation: {
    rows: DeliveryReconciliationRow[]
    mismatches: number
    other_warehouse_ledger_rows: number
  }
}
