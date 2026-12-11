/** Direct Distributor Dispatch: manual history only -- never a stock change. */

export interface DispatchLine {
  line_no: number
  item_id: string | null
  product_name: string
  sku: string | null
  unit: string
  quantity: number
}

export interface DispatchInvoice {
  filename: string
  content_type: string
  size_bytes: number
  uploaded_at: string | null
}

export interface Dispatch {
  id: string
  reference_no: string
  dispatched_at: string
  source_warehouse: { id: string; code: string | null; name: string | null }
  distributor_name: string
  document_no: string | null
  /** False only for records saved before dispatches deducted stock. */
  stock_deducted: boolean
  invoice: DispatchInvoice | null
  notes: string | null
  created_by: string | null
  created_at: string | null
  updated_at: string | null
  product_count: number
  total_quantity: number
  lines: DispatchLine[]
}

export interface DispatchList {
  items: Dispatch[]
  total_items: number
  page: number
  page_size: number
}

export interface DistributorOption {
  name: string
  source: "dispatch" | "party"
}

export interface DispatchCreateBody {
  idempotency_key: string
  dispatched_at: string
  source_warehouse_id: string
  distributor_name: string
  document_no: string | null
  notes: string | null
  lines: { item_id: string; quantity: number }[]
}
