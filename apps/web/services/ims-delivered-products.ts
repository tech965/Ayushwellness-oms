import { useQuery } from "@tanstack/react-query"

import { apiClient, REPORT_TIMEOUT_MS } from "@/lib/api-client"
import type { ApiResponse } from "@/types/api"
import type { DeliveredProductsReport } from "@/types/ims-delivered-products"

const BASE = "/ims/delivery-report"
const PATH = `${BASE}/delivered-products`

export interface DeliveredRange {
  date_from: string
  date_to: string
}

export function useDeliveredProducts(range: DeliveredRange, enabled = true) {
  return useQuery({
    queryKey: ["ims", "delivered-products", range],
    queryFn: async () => {
      const res = await apiClient.get<ApiResponse<DeliveredProductsReport>>(PATH, { params: range, timeout: REPORT_TIMEOUT_MS })
      if (res.data.data === null) throw new Error("Empty response")
      return res.data.data
    },
    enabled,
    retry: false,
  })
}

export type ReportKind = "delivered" | "rto"

export async function downloadProductReport(kind: ReportKind, range: DeliveredRange) {
  const res = await apiClient.get(`${BASE}/${kind}-products/export`, { params: range, responseType: "blob", timeout: REPORT_TIMEOUT_MS })
  const url = URL.createObjectURL(res.data as Blob)
  const a = document.createElement("a")
  a.href = url
  a.download = `${kind}-products_${range.date_from}_to_${range.date_to}.xlsx`
  a.click()
  URL.revokeObjectURL(url)
}
