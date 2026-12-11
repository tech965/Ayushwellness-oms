export const PACKAGING_UNITS = ["BOX", "OUTER", "SACHETS", "ZIPPER", "BOTTLE", "JAR"] as const
export type PackagingUnit = (typeof PACKAGING_UNITS)[number]

export type StockStatus = "in_stock" | "low_stock" | "out_of_stock"

export interface ImsWarehouse {
  id: string
  code: string
  name: string
  address: string | null
  description: string | null
  is_active: boolean
  sort_order: number
}

export interface WarehouseRef {
  id: string
  name: string | null
  code: string | null
}

export interface ImsItem {
  id: string
  kind: "finished" | "packaging"
  name: string
  sku: string | null
  category: string | null
  unit: PackagingUnit | null
  packaging_product_id: string | null
  shopify_product_id: string | null
  shopify_variant_id: string | null
  is_active: boolean
  low_stock_threshold: number | null
  effective_low_stock_threshold: number | null
  available?: number
}

export interface ImsItemDetail extends ImsItem {
  /** Stock of the whole product (all pack sizes), keyed by warehouse id. */
  available_by_warehouse: Record<string, number>
  by_warehouse: (ImsWarehouse & { quantity: number })[]
  total: number
  status: StockStatus
  packaging_product?: PackagingProduct
  sibling_variants?: ImsItem[]
}

export interface StockRow extends ImsItem {
  by_warehouse: Record<string, number>
  total: number
  status: StockStatus
}

export interface StockOverview {
  items: StockRow[]
  total_items: number
  page: number
  page_size: number
  warehouses: ImsWarehouse[]
  totals: { by_warehouse: Record<string, number>; total: number }
  /** Stock on bundle/kit records, which are not listed as products. */
  excluded_bundle_stock?: { by_warehouse: Record<string, number>; total: number }
}

export interface PackagingUnitCell {
  item_id: string
  quantity: number
  low_stock_threshold: number | null
  is_active: boolean
  by_warehouse: { warehouse_id: string; warehouse: string; code: string; quantity: number }[]
}

export interface ConversionRule {
  larger_unit: PackagingUnit
  smaller_unit: PackagingUnit
  ratio: number
}

export interface PackagingProduct {
  id: string
  name: string
  category: string | null
  shopify_product_id: string | null
  is_active: boolean
  notes: string | null
  tracked_units: PackagingUnit[]
  units: Partial<Record<PackagingUnit, PackagingUnitCell>>
  conversions: ConversionRule[]
  conversion_summary: string[]
}

export interface CatalogVariant {
  variant_id: string
  sku: string | null
  sku_missing: boolean
  title: string | null
  barcode: string | null
  image_url: string | null
  price: string | null
  item_id: string | null
  total_stock: number
  by_warehouse?: (ImsWarehouse & { quantity: number })[]
  status?: StockStatus | "not_tracked"
}

export interface CatalogProduct {
  product_id: string
  title: string
  category: string
  vendor: string | null
  status: string
  image_url: string | null
  variants: CatalogVariant[]
}

export interface CatalogStats {
  active_products: number
  total_products: number
  categories: number
  total_skus: number
  missing_sku_variants: number
}

export interface CatalogPage {
  items: CatalogProduct[]
  total_items: number
  page: number
  page_size: number
  stats: CatalogStats
  fetched_at: number
  truncated: boolean
}

export interface CatalogVariantHit {
  product_id: string
  variant_id: string
  label: string
  sku: string | null
  sku_missing: boolean
  category: string
  image_url: string | null
  barcode: string | null
  item_id: string | null
  total_stock: number
}

export type DeliveredStatusGroup =
  | "pending" | "dispatched" | "in_transit" | "out_for_delivery" | "delivered" | "ndr" | "rto" | "cancelled"

export interface DeliveredLine {
  product_name: string
  sku: string
  in_catalogue: boolean
  quantity: number
  order_lines: number
}

export interface DeliveredShipmentRow {
  shipment_id: string
  order_id: string
  order_number: string | null
  awb: string | null
  courier_name: string | null
  warehouse_code: string
  status: string
  status_group: DeliveredStatusGroup
  shipment_created_at: string | null
  dispatch_date: string | null
  dispatch_date_source: "pickup_scan" | "first_later_scan" | "shipment_record" | "not_available"
  expected_delivery_date: string | null
  delivered_date: string | null
  current_location: string | null
  latest_event: { status: string; description: string | null; location: string | null; event_timestamp: string | null } | null
  event_count: number
  shipments_for_order: number
  /** True when the order has a single shipment, so its order items are shown as this
   * parcel's contents. Inferred from the order; parcel contents are not recorded. */
  contents_from_order_items: boolean
  lines: DeliveredLine[]
  dispatched_quantity: number | null
}

export interface DeliveredShipments {
  items: DeliveredShipmentRow[]
  total_items: number
  page: number
  page_size: number
  summary: Record<DeliveredStatusGroup, number>
  tracking_source: {
    status: string
    last_sync_at: string | null
    last_successful_sync_at: string | null
    last_failure_at: string | null
    last_failure_message: string | null
  } | null
}

export interface ShipmentTimeline {
  shipment_id: string
  awb: string | null
  events: {
    status: string
    mapped_status: string | null
    description: string | null
    location: string | null
    courier_name: string | null
    event_timestamp: string | null
    source: string
  }[]
}

export interface Paged<T> {
  items: T[]
  total_items: number
  page: number
  page_size: number
}

export interface TransferLine {
  item: ImsItem
  quantity: number
}

export interface Transfer {
  id: string
  reference_no: string
  source: WarehouseRef
  destination: WarehouseRef
  notes: string | null
  created_by: string | null
  created_at: string
  lines: TransferLine[]
  total_quantity: number
  replayed?: boolean
  movements?: {
    movement_type: string
    warehouse_id: string
    item_id: string
    quantity_delta: number
    quantity_before: number
    quantity_after: number
  }[]
}

export interface Party {
  id: string
  name: string
  notes: string | null
  is_active: boolean
}

export interface StockReturn {
  id: string
  reference_no: string
  warehouse: WarehouseRef
  party: Party | null
  return_date: string
  document_no: string | null
  notes: string | null
  created_by: string | null
  created_at: string
  lines: TransferLine[]
  total_quantity: number
  replayed?: boolean
}

export interface Adjustment {
  id: string
  reference_no: string
  warehouse: WarehouseRef
  item: ImsItem
  adjustment_type: string
  direction: "in" | "out"
  quantity: number
  reason: string
  notes: string | null
  created_by: string | null
  created_at: string
  replayed?: boolean
}

export interface LedgerRow {
  id: string
  movement_type: string
  warehouse: WarehouseRef
  item: ImsItem
  quantity_delta: number
  quantity_before: number
  quantity_after: number
  reference_no: string | null
  transfer_id: string | null
  actor: string | null
  occurred_at: string
  notes: string | null
  /** Set only on Warehouse 402 shipment movements (shipment_out / shipment_return_in). */
  shipment?: LedgerShipment | null
}

export interface LedgerShipment {
  shipment_id: string
  order_id: string
  order_number: string | null
  awb: string | null
  direction: "inward" | "outward"
  courier_status: string
  courier_event_at: string | null
  source: string
  sold_skus?: string[]
  reconciliation?: boolean
}

export interface NamedLocation {
  label: string
  id: string
  code: string
  name: string
}

export interface CategoryOverviewSku {
  sku: string
  packaging: string
  item_id: string | null
  status: string | null
  found_in_catalog: boolean
  by_warehouse: Record<string, number>
  total: number
  product_id: string | null
  variant_id: string | null
}

/** One packaging variant of a product/flavour, for the Add Stock modal's
 * packaging dropdown -- no SKU code is shown in the UI, but the item/
 * product/variant ids are needed to resolve (or create) the IMS item and
 * post the adjustment against the right packaging. */
export interface PackagingOption {
  sku: string
  packaging: string
  item_id: string | null
  product_id: string | null
  variant_id: string | null
}

/** A flavour (Herbal Masala) or a product (Ayurvedic/Nutraceutical) -- the
 * middle level of Category -> group -> SKU. Displayed as a single
 * product-level row (`by_warehouse`/`total` already sum every packaging
 * SKU in the group, so nothing is double-counted); `skus` is kept for
 * other consumers but no longer rendered on the Categories page. */
export interface CategoryOverviewGroup {
  name: string
  skus: CategoryOverviewSku[]
  total: number
  by_warehouse: Record<string, number>
  image_url: string | null
  packaging_options: PackagingOption[]
}

export interface CategoryOverviewEntry {
  category: string
  groups: CategoryOverviewGroup[]
  total_products: number
  total_skus: number
  total_stock: number
}

export interface UnclassifiedProduct {
  title: string
  sku: string
  current_category: string | null
  found_in_catalog: boolean
}

export interface CategoriesOverview {
  items: CategoryOverviewEntry[]
  locations: NamedLocation[]
  unclassified: UnclassifiedProduct[]
  /** Finished stock of products that no category above lists. */
  other_stock: { by_warehouse: Record<string, number>; total: number }
}

export interface Dashboard {
  filters: Record<string, string | null>
  cards: {
    total_physical_stock: number
    packaging_stock_by_unit: Record<string, number>
    total_warehouses: number
    active_warehouses: number
    low_stock_items: number
    out_of_stock_items: number
    recent_stock_movements: number
    tracked_finished_items: number
    tracked_packaging_items: number
  }
  warehouses: (ImsWarehouse & {
    distinct_products: number
    finished_skus: number
    finished_quantity: number
    packaging_quantity_by_unit: Record<string, number>
    low_stock_count: number
    movements_in_range: number
    last_activity: string | null
  })[]
  named_locations: (NamedLocation & { finished_quantity: number })[]
  stock_distribution: { warehouse: string; code: string; finished: number; packaging: number }[]
  category_stock: { category: string; quantity: number }[]
  low_stock: (ImsItem & { total: number; by_warehouse: Record<string, number> })[]
  out_of_stock: (ImsItem & { total: number; by_warehouse: Record<string, number> })[]
  recent_transfers: Transfer[]
  recent_returns: StockReturn[]
  recent_adjustments: Adjustment[]
  catalog: (CatalogStats & { truncated: boolean; fetched_at: number }) | null
  warnings: string[]
  categories: string[]
}

export interface ReportData {
  name: string
  title: string
  subtitle: string
  columns: string[]
  rows: (string | number)[][]
  truncated?: boolean
}

export interface WarehouseDateTotals {
  opening: number
  /** Stock entering the business (stock-in, opening, increases). Never a transfer. */
  inward: number
  /** Stock leaving the business (courier deductions, decreases, damage). Never a transfer. */
  outward: number
  /** Stock moved between warehouses. Equal and opposite company-wide. */
  transfer_in: number
  transfer_out: number
  closing: number
}

export interface WarehouseDateSummaryRow extends WarehouseDateTotals {
  warehouse: WarehouseRef
}

export interface WarehouseDateSummary {
  date_from: string
  date_to: string
  all_warehouses: WarehouseDateTotals
  warehouses: WarehouseDateSummaryRow[]
}

export interface ItemDateSummaryRow extends WarehouseDateTotals {
  item: ImsItem
}

export interface ItemDateSummary {
  date_from: string
  date_to: string
  warehouse_id: string | null
  items: ItemDateSummaryRow[]
  total_items: number
  page: number
  page_size: number
}

export const MOVEMENT_LABELS: Record<string, string> = {
  opening_balance: "Opening balance",
  inward: "Stock inward",
  outward: "Stock outward",
  transfer_out: "Transfer out",
  transfer_in: "Transfer in",
  return_in: "External return",
  adjustment_in: "Adjustment (+)",
  adjustment_out: "Adjustment (−)",
  damaged: "Damaged",
  missing: "Missing",
  shipment_out: "Auto deduction · Courier pickup",
  shipment_return_in: "RTO restoration · staff confirmed",
}

export const ADJUSTMENT_TYPES = [
  { value: "increase", label: "Increase in stock", direction: "in" },
  { value: "decrease", label: "Decrease in stock", direction: "out" },
  { value: "damaged", label: "Damaged stock", direction: "out" },
  { value: "missing", label: "Missing stock", direction: "out" },
  { value: "count_correction", label: "Correction after physical count", direction: null },
  { value: "other", label: "Other (justified)", direction: null },
] as const
