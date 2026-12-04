import { keepPreviousData, useQuery } from "@tanstack/react-query"

import { apiClient, REPORT_TIMEOUT_MS } from "@/lib/api-client"
import type { ApiResponse } from "@/types/api"
import type { CohortMonth, CohortQuery, OrderCohortReport } from "@/types/ims-order-cohort"

const BASE = "/ims/delivery-report/order-cohort"

/** Only the filters that are set, so an empty search never reaches the API. */
function params(query: CohortQuery): Record<string, string | number> {
  return Object.fromEntries(Object.entries(query).filter(([, v]) => v !== undefined && v !== "" && v !== null)) as Record<
    string,
    string | number
  >
}

/** The IST months that have stored Shopify orders, newest first. */
export function useCohortMonths() {
  return useQuery({
    queryKey: ["ims", "order-cohort", "months"],
    queryFn: async () => {
      const res = await apiClient.get<ApiResponse<{ months: CohortMonth[] }>>(`${BASE}/months`, { timeout: REPORT_TIMEOUT_MS })
      if (res.data.data === null) throw new Error("Empty response")
      return res.data.data.months
    },
    retry: false,
    staleTime: 60_000,
  })
}

export function useOrderCohort(query: CohortQuery, enabled = true) {
  return useQuery({
    queryKey: ["ims", "order-cohort", query],
    queryFn: async () => {
      const res = await apiClient.get<ApiResponse<OrderCohortReport>>(BASE, { params: params(query), timeout: REPORT_TIMEOUT_MS })
      if (res.data.data === null) throw new Error("Empty response")
      return res.data.data
    },
    enabled,
    retry: false,
    // Keep the last report on screen while a filter or page change loads.
    placeholderData: keepPreviousData,
  })
}

/** The six-sheet Excel for the month, with the same order and exception filters as the page. */
export async function downloadOrderCohort(query: CohortQuery) {
  const { page, page_size, ...filters } = query
  void page
  void page_size
  const res = await apiClient.get(`${BASE}/export`, { params: params(filters as CohortQuery), responseType: "blob", timeout: REPORT_TIMEOUT_MS })
  const url = URL.createObjectURL(res.data as Blob)
  const a = document.createElement("a")
  a.href = url
  a.download = `order-cohort_${query.month}.xlsx`
  a.click()
  URL.revokeObjectURL(url)
}
