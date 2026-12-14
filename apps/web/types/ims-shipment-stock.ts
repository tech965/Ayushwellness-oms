export type ShipmentStockStatus =
  | "awaiting_trigger"
  | "blocked"
  | "needs_review"
  | "deducted"
  | "awaiting_return_verification"
  | "return_confirmed"
  | "cancelled"
  | "not_eligible"

export interface ShipmentStockActivation {
  controls?: {
    courier_tracking_ingestion: boolean
    oms_box_inventory: boolean
    warehouse_402_stock: boolean
  }
  count_at?: string | null
  active: boolean
  blockers: string[]
  start_at: string | null
  stock_count_reference: string | null
  warehouse_code: string
}

export interface ShipmentStockRow {
  shipment_id: string
  order_id: string
  order_number: string | null
  awb: string | null
  status: ShipmentStockStatus | null
  reason_code: string | null
  reason_detail: {
    skus?: string[]
    statuses?: string[]
    product?: string
    products?: { product: string; available: number; required: number }[]
  } | null
  contents_confirmed_at: string | null
  ofd_at: string | null
  deducted_at: string | null
  rto_delivered_at: string | null
  return_confirmed_at: string | null
  return_notes: string | null
  manual_handled_at?: string | null
  manual_note?: string | null
}

export interface ShipmentStockList {
  items: ShipmentStockRow[]
  total_items: number
  page: number
  page_size: number
  counts: Partial<Record<ShipmentStockStatus, number>>
}

export interface ShipmentOrderItem {
  order_item_id: string
  sku: string
  product_name: string
  ordered_quantity: number
  confirmed_on_other_awbs: number
  remaining_quantity: number
  confirmed_quantity: number | null
  /** Only for a single-AWB order; never used until a person confirms it. */
  suggested_quantity: number | null
  conversions: { product: string | null; units_per_sale: number; count_unit: string }[]
}

export interface ShipmentStockMovement {
  movement_id: string
  kind: "deduction" | "restoration"
  product: string
  quantity: number
  count_unit: string
  skus: string[]
  created_at: string | null
  return: { sellable_quantity: number; damaged_quantity: number; not_received_quantity: number } | null
}

export type RtoDecision = "still_in_stock" | "already_removed" | "handled_elsewhere"
export type RtoView = "awaiting" | "unreconciled" | "reconciled"

/** One NimbusPost return received without a stock deduction. */
export interface RtoReceipt {
  receipt_id: string
  shipment_id: string
  order_number: string | null
  awb: string | null
  courier_event_at: string | null
  rto_source: string
  confirmed_at: string | null
  confirmed_by: string | null
  notes: string | null
  left_warehouse_at: string | null
  stock_count_at: string | null
  lines: {
    receipt_line_id: string
    product: string
    count_unit: string
    expected_quantity: number
    sellable_quantity: number
    damaged_quantity: number
    missing_quantity: number
    skus: string[]
  }[]
  reconciliation: {
    decision: RtoDecision
    label: string
    note: string
    decided_at: string | null
    decided_by: string | null
    adjustments: {
      adjustment_id: string
      reference_no: string
      product: string
      type: string
      direction: "in" | "out"
      quantity: number
      count_unit: string
    }[]
  } | null
  /** What each choice would change. Null once reconciled. */
  options:
    | {
        decision: RtoDecision
        label: string
        changes: { product: string; type: string; quantity_change: number; count_unit: string }[]
      }[]
    | null
  related_entries: {
    occurred_at: string | null
    movement_type: string
    product: string
    quantity_change: number
    reference_no: string | null
    notes: string | null
  }[]
}

export interface RtoBlock {
  applicable: boolean
  rto_delivered_at?: string | null
  rto_source?: string | null
  has_deduction?: boolean
  can_receive?: boolean
  blocker?: string | null
  blocker_skus?: string[]
  expected?: {
    product_key: string
    product: string
    count_unit: string
    expected_quantity: number
    skus: string[]
  }[]
  receipt?: RtoReceipt | null
}

export interface RtoList {
  view: RtoView
  items: {
    shipment_id: string
    receipt_id: string | null
    order_number: string | null
    awb: string | null
    rto_delivered_at: string | null
    has_deduction: boolean
    confirmed_at: string | null
    decision: RtoDecision | null
  }[]
  total_items: number
  page: number
  page_size: number
  counts: Record<RtoView, number>
}

/** Always warehouse 402 (`basis` is "warehouse_402"). */
export interface SourceWarehouse {
  id: string | null
  code: string | null
  name: string | null
  basis: "warehouse_402"
}

export interface ShipmentStockDetail extends ShipmentStockRow {
  rto?: RtoBlock
  source_warehouse_id?: string | null
  source_warehouse?: SourceWarehouse
  courier_status: string
  active_shipments_for_order: number
  contents_locked: boolean
  can_confirm_return: boolean
  can_mark_manual: boolean
  order_items: ShipmentOrderItem[]
  movements: ShipmentStockMovement[]
  events: { status: string; source: string; event_timestamp: string | null; counts_for_stock: boolean }[]
}

export interface ShipmentLookupHit {
  shipment_id: string
  awb: string | null
  order_number: string | null
  courier_status: string
}

export interface ShipmentMovementRecord {
  ledger_id: string
  /** A restoration points back at the deduction it returns. */
  original_movement_id?: string | null
  original_reference_no?: string | null
  event_type: string
  trigger: string | null
  order_id: string
  order_number: string | null
  shipment_id: string
  awb: string | null
  product_id: string
  product: string
  skus: string[]
  warehouse_code: string
  quantity: number
  quantity_change: number
  count_unit: string
  previous_stock: number
  new_stock: number
  reference_no: string | null
  actor: string | null
  courier_event_at: string | null
  occurred_at: string | null
  /** "deduction" (courier pickup) or "restoration" (a confirmed RTO receipt). */
  kind: "deduction" | "restoration"
  /** The IMS product's SKU. */
  sku: string | null
  /** "Shiprocket" or "NimbusPost". */
  courier: string | null
  /** The order number or AWB looks like seeded demo/test data. A label only. */
  looks_like_test_data: boolean
}

export interface ShipmentMovementHistory {
  items: ShipmentMovementRecord[]
  total_items: number
  /** Units over the whole filtered list (not just this page). */
  totals: { deducted_units: number; added_units: number }
  page: number
  page_size: number
}

export interface StockSummary {
  warehouse_code: string
  deductions: { entries: number; units: number }
  additions: { entries: number; units: number }
  /** Returned parcels waiting for staff to record what arrived. */
  awaiting_receipt: number
  /** Ledger entries that look like demo/test data. */
  test_entries: number
  /** Today (IST): courier shipments and the stock that actually moved. */
  today?: {
    day: string
    picked_up_shipments: number
    rto_delivered_shipments: number
    deductions: { entries: number; units: number }
    additions: { entries: number; units: number }
    unmatched_awbs: number
    /** Shipments the automation is holding for a person, by reason. */
    held_shipments?: { total: number; by_reason: Record<string, number> }
  }
}

export interface CourierDayMovement {
  product: string
  sku: string | null
  quantity: number
  count_unit: string
  at: string | null
}

export type CourierDayStockStatus =
  | "deducted"
  | "rto_awaiting_receipt"
  | "rto_added"
  | "rto_added_before_count"
  | "rto_received_nothing_sellable"
  | "rto_received_without_deduction"
  | "not_deducted"
  | "no_movement"

/** One AWB with a Picked Up or RTO Delivered scan on the day. */
export interface CourierDayRow {
  shipment_id: string
  order_number: string | null
  awb: string | null
  courier: string | null
  latest_status: "picked_up" | "rto_delivered" | null
  event_at: string | null
  picked_up_at: string | null
  rto_delivered_at: string | null
  lines: { product: string; sku: string | null; ordered_quantity: number; in_this_parcel: number | null; sku_mapped: boolean }[]
  /** Units this parcel should move, from the business-verified SKU table. Never applied by itself. */
  expected: { product: string; unit: string; units: number }[]
  deducted: CourierDayMovement[]
  added: CourierDayMovement[]
  stock_status: CourierDayStockStatus
  stock_reason: string | null
  unmapped_skus: string[]
  issues: ("no_order_lines" | "empty_sku" | "sku_not_mapped" | "multi_parcel_order" | "not_in_sku_table")[]
  parcels_for_order: number
  looks_like_test_data: boolean
}

export interface CourierDayUnmatched {
  courier: string
  awb: string | null
  courier_order: string | null
  latest_status: string
  event_at: string
  time_from_courier: boolean
  deliveries: number
}

export interface CourierDay {
  day: string
  status: "picked_up" | "rto_delivered" | null
  items: CourierDayRow[]
  total_items: number
  page: number
  page_size: number
  unmatched: CourierDayUnmatched[]
  /** The same day's totals (all statuses). */
  summary?: NonNullable<StockSummary["today"]>
}

export interface WarehouseStockRow {
  item_id: string
  sku: string | null
  name: string
  /** The verified-table product, or null for bundles and records it does not cover. */
  product: string | null
  unit: string | null
  balance: number
  deducted: number
  added: number
  in_sku_table: boolean
}

export interface WarehouseStock {
  day: string
  warehouse_code: string
  items: WarehouseStockRow[]
  totals: { balance: number; deducted: number; added: number }
}

export interface CourierAlert {
  kind: string
  courier: string
  shipment_id: string
  order_number: string | null
  awb: string | null
  reported_at: string | null
  courier_status: string
  message: string | null
}

export interface CourierAlerts {
  damaged_or_lost: CourierAlert[]
  stale: CourierAlert[]
  stale_days: number
  limit: number
}

/** ok: true passes, false needs action, null cannot be judged here. */
export interface SetupCheck {
  key: string
  label: string
  ok: boolean | null
  detail: string
}

export interface CourierSetup {
  checked_at: string
  scope: string
  common: SetupCheck[]
  shiprocket: { checks: SetupCheck[] }
  nimbuspost: { checks: SetupCheck[] }
}

export interface SkuRule {
  sku: string
  variant_title: string | null
  approved: boolean
  components: {
    ims_item_id: string
    product: string
    units_per_sale: number
    count_unit: string
    approved_at: string | null
  }[]
}

export interface CourierDelivery {
  webhook_event_id: string
  courier: string
  awb: string | null
  courier_order: string | null
  courier_status: string | null
  received_at: string | null
  outcome: "matched" | "unmatched" | "failed" | "stale" | "ignored" | "pending"
  reason: string | null
  attempts: number
  automatic_retry: boolean
  can_link: boolean
  deliveries?: number
}

export interface CourierEventRow {
  shipment_id: string
  order_number: string | null
  awb: string | null
  courier: string
  status: string
  meaning: string | null
  event_at: string | null
  received_at: string | null
  stock_status: string | null
  reason_code: string | null
}

export interface WaitingParcel {
  shipment_id: string
  order_number: string | null
  awb: string | null
  courier_status: string
  stock_status: string | null
  reason_code: string | null
}

export interface CourierActivity {
  counts: {
    deductions: number
    restorations: number
    blocked: number
    needs_review: number
    pending_contents: number
    pending_returns: number
    unmatched: number
    failed: number
    stale: number
    open_deliveries: number
    duplicates_7_days: number
    other_source_events: number
  }
  courier_events: CourierEventRow[]
  webhooks: CourierDelivery[]
  unmatched: CourierDelivery[]
  pending_contents: WaitingParcel[]
  pending_returns: WaitingParcel[]
  linked: LinkedAwb[]
  page_size: number
}

export interface LinkedAwb {
  shipment_id: string
  awb: string | null
  order_number: string | null
  linked_at: string | null
  can_unlink: boolean
}

export interface LinkShipment {
  shipment_id: string
  reference: string | null
  shiprocket_shipment_id: string | null
  awb: string | null
  courier_status: string
  source: string
  contents: { sku: string; quantity: number }[]
  contents_confirmed_at: string | null
  selectable: boolean
  why_not: string | null
}

export interface LinkCandidates {
  awb: string
  order: { id: string; order_number: string; status: string; cancelled: boolean }
  order_items: { sku: string; product_name: string; quantity: number }[]
  shipments: LinkShipment[]
  can_create_new: boolean
}

export interface ReplayResult {
  applied: number
  unmatched: number
  failed: number
  skipped: number
  reason: string | null
  shipment_id: string | null
}

export interface VerifiedTableEntry {
  sku: string
  product: string
  category: string
  unit: string
  units_per_sale: number
  stock_sku: string
  stock_item_id: string | null
  state: "ready" | "approved" | "held" | "replace"
  reason: string | null
}

export interface VerifiedTablePlan {
  items: VerifiedTableEntry[]
  counts: Partial<Record<VerifiedTableEntry["state"], number>>
}
