import { useQuery } from "@tanstack/react-query"

import { apiClient } from "@/lib/api-client"
import type { ApiResponse } from "@/types/api"
import type { DeliveryReport } from "@/types/ims-delivery-report"

export interface DeliveryRange {
  date_from: string
  date_to: string
}

export function useDeliveryReport(range: DeliveryRange, enabled = true) {
  return useQuery({
    // Under "ims" so a return receipt or stock change refreshes the report.
    queryKey: ["ims", "delivery-report", range],
    queryFn: async () => {
      const res = await apiClient.get<ApiResponse<DeliveryReport>>("/ims/delivery-report", { params: range })
      if (res.data.data === null) throw new Error("Empty response")
      return res.data.data
    },
    enabled,
    retry: false,
  })
}

export async function downloadDeliveryReport(range: DeliveryRange, includeAudit: boolean) {
  const res = await apiClient.get("/ims/delivery-report/export", {
    params: { ...range, include_audit: includeAudit },
    responseType: "blob",
  })
  const url = URL.createObjectURL(res.data as Blob)
  const a = document.createElement("a")
  a.href = url
  a.download = `delivered-rto-report_${range.date_from}_to_${range.date_to}.xlsx`
  a.click()
  URL.revokeObjectURL(url)
}
