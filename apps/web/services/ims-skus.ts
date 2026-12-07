import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"

import { apiClient } from "@/lib/api-client"
import type { ApiResponse } from "@/types/api"
import type { RegistrySku, SkuList, SkuSyncResult } from "@/types/ims-skus"

export interface SkuListParams {
  q?: string
  source?: string
  status?: string
  page: number
  page_size: number
}

function clean(params: SkuListParams) {
  return Object.fromEntries(Object.entries(params).filter(([, v]) => v !== undefined && v !== ""))
}

export function useSkuRegistry(params: SkuListParams) {
  return useQuery({
    queryKey: ["ims", "sku-registry", params],
    queryFn: async () => {
      const res = await apiClient.get<ApiResponse<SkuList>>("/ims/skus", { params: clean(params) })
      if (res.data.data === null) throw new Error("Empty response")
      return res.data.data
    },
    placeholderData: (p) => p,
  })
}

/** Every SKU change can alter what stock and the reports show, so all IMS data is refreshed. */
function useSkuMutation<TIn, TOut>(fn: (input: TIn) => Promise<TOut>) {
  const qc = useQueryClient()
  return useMutation({ mutationFn: fn, onSuccess: () => qc.invalidateQueries({ queryKey: ["ims"] }) })
}

export const useCreateSku = () =>
  useSkuMutation(async (b: { sku: string; name: string; category?: string | null }) => {
    const res = await apiClient.post<ApiResponse<RegistrySku & { matched_catalogue: boolean }>>("/ims/skus", b)
    return res.data.data as RegistrySku & { matched_catalogue: boolean }
  })

export const useSyncSkus = () =>
  useSkuMutation(async () => (await apiClient.post<ApiResponse<SkuSyncResult>>("/ims/skus/sync", undefined, { timeout: 120_000 })).data.data as SkuSyncResult)

export const useSetSkuStatus = () =>
  useSkuMutation(async (b: { id: string; is_active: boolean; reason?: string }) => {
    const { id, ...body } = b
    return (await apiClient.patch<ApiResponse<RegistrySku>>(`/ims/skus/${id}/status`, body)).data.data as RegistrySku
  })
