export interface RegistrySku {
  id: string
  sku: string
  name: string
  category: string | null
  source: "synced" | "manual"
  is_active: boolean
  /** True when the SKU is also in the OMS product catalogue. */
  in_catalogue: boolean
  last_synced_at: string | null
  status_changed_at: string | null
  status_reason: string | null
  created_at: string | null
  updated_at: string | null
}

export interface SkuList {
  items: RegistrySku[]
  total_items: number
  page: number
  page_size: number
  summary: { active: number; inactive: number; last_synced_at: string | null }
}

export interface SkuSyncResult {
  created: number
  linked: number
  updated: number
  unchanged: number
  not_in_catalogue: number
  catalogue_skus: number
  synced_at: string
}
