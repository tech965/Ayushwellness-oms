import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"

import { apiClient } from "@/lib/api-client"
import type { ApiResponse } from "@/types/api"
import type { Dispatch, DispatchCreateBody, DispatchList, DistributorOption } from "@/types/ims-dispatches"

const BASE = "/ims/distributor-dispatches"

export interface DispatchFilters {
  q?: string
  warehouse_id?: string
  distributor?: string
  date_from?: string
  date_to?: string
}

function clean(params: object) {
  return Object.fromEntries(Object.entries(params).filter(([, v]) => v !== undefined && v !== null && v !== ""))
}

export function useDispatches(params: DispatchFilters & { page: number; page_size: number }) {
  return useQuery({
    queryKey: ["ims", "distributor-dispatches", params],
    queryFn: async () => {
      const res = await apiClient.get<ApiResponse<DispatchList>>(BASE, { params: clean(params) })
      if (res.data.data === null) throw new Error("Empty response")
      return res.data.data
    },
    placeholderData: (p) => p,
  })
}

export function useDistributors() {
  return useQuery({
    queryKey: ["ims", "distributor-dispatch-distributors"],
    queryFn: async () =>
      (await apiClient.get<ApiResponse<{ items: DistributorOption[] }>>(`${BASE}/distributors`)).data.data?.items ?? [],
  })
}

/** A dispatch deducts stock, so every IMS query (Stock Overview, totals, history) is refreshed. */
function useDispatchMutation<TIn>(fn: (input: TIn) => Promise<Dispatch>) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: fn,
    onSuccess: () => qc.invalidateQueries({ queryKey: ["ims"] }),
  })
}

export const useCreateDispatch = () =>
  useDispatchMutation(async ({ body, invoice }: { body: DispatchCreateBody; invoice: File | null }) => {
    const form = new FormData()
    form.append("payload", JSON.stringify(body))
    if (invoice) form.append("invoice", invoice)
    return (await apiClient.post<ApiResponse<Dispatch>>(BASE, form, { timeout: 120_000 })).data.data as Dispatch
  })

export const useAttachInvoice = () =>
  useDispatchMutation(async ({ id, invoice }: { id: string; invoice: File }) => {
    const form = new FormData()
    form.append("invoice", invoice)
    return (await apiClient.post<ApiResponse<Dispatch>>(`${BASE}/${id}/invoice`, form, { timeout: 120_000 })).data.data as Dispatch
  })

/** Opens the uploaded invoice in a new tab (fetched with the user's login, so a plain link would not work). */
export async function openDispatchInvoice(id: string) {
  const tab = window.open("", "_blank")
  try {
    const res = await apiClient.get(`${BASE}/${id}/invoice`, { responseType: "blob" })
    const url = URL.createObjectURL(res.data as Blob)
    if (tab) tab.location.href = url
    else window.location.assign(url)
    setTimeout(() => URL.revokeObjectURL(url), 60_000)
  } catch (e) {
    tab?.close()
    throw e
  }
}

export async function downloadDispatchExport(params: DispatchFilters) {
  const res = await apiClient.get(`${BASE}/export`, { params: clean(params), responseType: "blob" })
  const url = URL.createObjectURL(res.data as Blob)
  const a = document.createElement("a")
  a.href = url
  a.download = "ims-distributor-history.xlsx"
  a.click()
  URL.revokeObjectURL(url)
}
