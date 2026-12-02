import { useQuery } from "@tanstack/react-query"

import { apiClient } from "@/lib/api-client"
import type { ApiResponse } from "@/types/api"
import type { ImsAnalytics } from "@/types/ims-analytics"

export function useImsAnalytics(params: Record<string, string | undefined>) {
  return useQuery({
    // Under "ims" so every IMS stock mutation refreshes the charts too.
    queryKey: ["ims", "analytics", params],
    queryFn: async () => {
      const clean = Object.fromEntries(Object.entries(params).filter(([, v]) => v))
      const res = await apiClient.get<ApiResponse<ImsAnalytics>>("/ims/analytics", { params: clean })
      if (res.data.data === null) throw new Error("Empty response")
      return res.data.data
    },
    placeholderData: (previous) => previous,
    retry: false,
  })
}
