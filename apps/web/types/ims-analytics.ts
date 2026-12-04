/** `null` always means "cannot be known" -- never zero. */
export interface AnalyticsUnit {
  approved: boolean
  key: string
  label: string
  kind: "finished" | "packaging"
  products: number
  quantity: number | null
  products_with_records: number
}

export interface Flows {
  inward: number | null
  outward: number | null
  adjustments_in: number | null
  adjustments_out: number | null
  transfers_in: number | null
  transfers_out: number | null
  opening_loaded: number | null
}

export interface BalancePeriod extends Flows {
  start: string
  end: string
  has_data: boolean
  opening: number | null
  closing: number | null
}

export interface Section {
  available: boolean
  reason: string | null
}

export interface Metric {
  value: number | null
  reason: string | null
  note: string | null
}

export interface ImsAnalytics {
  filters: {
    date_from: string
    date_to: string
    granularity: "day" | "week" | "month"
    warehouse_id: string | null
    category: string | null
    q: string | null
    unit: string | null
  }
  units: AnalyticsUnit[]
  unapproved: { products: number; names: string[] }
  dispatch_tracking: { tracked: boolean; active: boolean; since: string | null; until: string | null }
  health: Section & {
    healthy: number
    low_stock: number
    out_of_stock: number
    no_history: number
    no_threshold: number
    categories: { category: string; products: number }[]
  }
  balance: Section & {
    history_start: string | null
    periods: BalancePeriod[]
    totals: (Flows & { opening: number | null; closing: number }) | null
    history: { inward: number; outward: number } | null
  }
  warehouses: Section & {
    rows: { id: string; code: string; name: string; quantity: number | null; highlight: boolean; selected: boolean | null }[]
  }
  top_stock: Section & { rows: { product: string; quantity: number }[] }
  category_stock: Section & { rows: { category: string; quantity: number; products: number }[] }
  fastest_moving: Section & { rows: { product: string; quantity: number }[] }
  adjustments: Section & {
    rows: { key: string; label: string; added: number | null; removed: number | null; entries: number | null; reason: string | null }[]
  }
  rto: Record<
    "initiated" | "delivered" | "awaiting_oms" | "awaiting_ims" | "sellable_restored" | "damaged_received",
    Metric
  >
}
