import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"

import { apiClient, REPORT_TIMEOUT_MS } from "@/lib/api-client"
import type { ApiResponse } from "@/types/api"
import type {
  CourierActivity,
  CourierAlerts,
  CourierDay,
  CourierSetup,
  LinkCandidates,
  ReplayResult,
  RtoDecision,
  RtoList,
  RtoReceipt,
  RtoView,
  ShipmentLookupHit,
  ShipmentMovementHistory,
  ShipmentStockActivation,
  ShipmentStockDetail,
  ShipmentStockList,
  SkuRule,
  StockSummary,
  VerifiedTablePlan,
  WarehouseStock,
} from "@/types/ims-shipment-stock"

const BASE = "/ims/shipment-stock"

async function get<T>(url: string, params?: Record<string, string | number>, timeout?: number): Promise<T> {
  const res = await apiClient.get<ApiResponse<T>>(`${BASE}${url}`, { params, timeout })
  if (res.data.data === null) throw new Error("Empty response")
  return res.data.data
}

async function send<T>(method: "post" | "put", url: string, body?: unknown): Promise<T> {
  const res = await apiClient.request<ApiResponse<T>>({ method, url: `${BASE}${url}`, data: body })
  return res.data.data as T
}

/** Every change re-reads all IMS data: stock is never updated optimistically. */
function useStockMutation<TIn, TOut>(fn: (input: TIn) => Promise<TOut>) {
  const qc = useQueryClient()
  return useMutation({ mutationFn: fn, onSettled: () => qc.invalidateQueries({ queryKey: ["ims"] }) })
}

export const useActivation = () =>
  useQuery({
    queryKey: ["ims", "shipment-stock", "status"],
    queryFn: () => get<ShipmentStockActivation>("/status"),
    retry: false,
  })

export function useShipmentStockList(params: { view: string; q: string; page: number }) {
  return useQuery({
    queryKey: ["ims", "shipment-stock", "list", params],
    queryFn: () =>
      get<ShipmentStockList>("/shipments", {
        view: params.view,
        page: params.page,
        page_size: 25,
        ...(params.q ? { q: params.q } : {}),
      }),
    placeholderData: (p) => p,
    retry: false,
  })
}

export interface MovementHistoryParams {
  q: string
  kind?: "deduction" | "restoration"
  date_from?: string
  date_to?: string
  page: number
  page_size?: number
}

export const useMovementHistory = (params: MovementHistoryParams) =>
  useQuery({
    queryKey: ["ims", "shipment-stock", "history", params],
    queryFn: () =>
      get<ShipmentMovementHistory>("/history", {
        page: params.page,
        page_size: params.page_size ?? 25,
        ...(params.q ? { q: params.q } : {}),
        ...(params.kind ? { kind: params.kind } : {}),
        ...(params.date_from ? { date_from: params.date_from } : {}),
        ...(params.date_to ? { date_to: params.date_to } : {}),
      }),
    placeholderData: (p) => p,
    retry: false,
  })

export const useWarehouseStock = (day?: string) =>
  useQuery({
    queryKey: ["ims", "shipment-stock", "warehouse-stock", day ?? "today"],
    queryFn: () => get<WarehouseStock>("/warehouse-stock", day ? { day } : undefined, REPORT_TIMEOUT_MS),
    placeholderData: (p) => p,
    refetchInterval: 120_000,
    retry: false,
  })

export const useCourierDay = (params: {
  status?: "picked_up" | "rto_delivered"
  day?: string
  q: string
  page: number
  page_size: number
}) =>
  useQuery({
    queryKey: ["ims", "shipment-stock", "courier-day", params],
    queryFn: () =>
      get<CourierDay>(
        "/courier-day",
        {
          page: params.page,
          page_size: params.page_size,
          ...(params.day ? { day: params.day } : {}),
          ...(params.status ? { status: params.status } : {}),
          ...(params.q ? { q: params.q } : {}),
        },
        REPORT_TIMEOUT_MS
      ),
    placeholderData: (p) => p,
    refetchInterval: 120_000,
    retry: false,
  })

export const useStockSummary = () =>
  useQuery({
    queryKey: ["ims", "shipment-stock", "summary"],
    queryFn: () => get<StockSummary>("/summary", undefined, REPORT_TIMEOUT_MS),
    refetchInterval: 60_000,
    retry: false,
  })

export const useCourierAlerts = () =>
  useQuery({
    queryKey: ["ims", "shipment-stock", "courier-alerts"],
    queryFn: () => get<CourierAlerts>("/courier-alerts"),
    retry: false,
  })

export const useCourierSetup = () =>
  useQuery({
    queryKey: ["ims", "shipment-stock", "courier-setup"],
    queryFn: () => get<CourierSetup>("/courier-setup"),
    retry: false,
  })

export const useShipmentLookup = (q: string) =>
  useQuery({
    queryKey: ["ims", "shipment-stock", "lookup", q],
    queryFn: () => get<{ items: ShipmentLookupHit[] }>("/lookup", { q }).then((d) => d.items),
    enabled: q.length >= 3,
    retry: false,
  })

export const useShipmentStockDetail = (id: string) =>
  useQuery({
    queryKey: ["ims", "shipment-stock", "detail", id],
    queryFn: () => get<ShipmentStockDetail>(`/shipments/${id}`),
    retry: false,
  })

export const useConfirmContents = (id: string) =>
  useStockMutation((input: { lines: { order_item_id: string; quantity: number }[] }) =>
    send<ShipmentStockDetail>("put", `/shipments/${id}/contents`, { ...input, parcel_checked: true })
  )

export const useConfirmReturn = (id: string) =>
  useStockMutation(
    (body: {
      lines: { movement_id: string; sellable_quantity: number; damaged_quantity: number }[]
      notes: string | null
    }) =>
      send<ShipmentStockDetail>("post", `/shipments/${id}/return-receipt`, {
        ...body,
        physically_received: true,
      })
  )

export const useHandleManually = (id: string) =>
  useStockMutation((note: string) => send<ShipmentStockDetail>("post", `/shipments/${id}/manual`, { note }))

export const useRetryShipment = (id: string) =>
  useStockMutation(() => send<ShipmentStockDetail>("post", `/shipments/${id}/retry`))

export function useRtoReturns(params: { view: RtoView; q: string; page: number }) {
  return useQuery({
    queryKey: ["ims", "shipment-stock", "rto-returns", params],
    queryFn: () =>
      get<RtoList>("/rto-returns", {
        view: params.view,
        page: params.page,
        page_size: 25,
        ...(params.q ? { q: params.q } : {}),
      }),
    placeholderData: (p) => p,
    retry: false,
  })
}

export const useReceiveRto = (shipmentId: string) =>
  useStockMutation(
    (body: {
      lines: { product_key: string; expected_quantity: number; sellable_quantity: number; damaged_quantity: number }[]
      notes: string | null
    }) =>
      send<RtoReceipt>("post", `/shipments/${shipmentId}/rto-receipt`, { ...body, physically_received: true })
  )

export const useReconcileRto = (receiptId: string) =>
  useStockMutation((body: { decision: RtoDecision; note: string }) =>
    send<RtoReceipt>("post", `/rto-receipts/${receiptId}/reconcile`, { ...body, confirmed: true })
  )

export const useCourierActivity = (pages: { unmatched_page: number; contents_page: number; returns_page: number }) =>
  useQuery({
    queryKey: ["ims", "shipment-stock", "activity", pages],
    // Reads whole webhook and event tables: allowed the report time, not the 15 s default
    // (on the live data it took 30+ seconds before it was grouped in the database).
    queryFn: () => get<CourierActivity>("/activity", pages, REPORT_TIMEOUT_MS),
    placeholderData: (p) => p,
    refetchInterval: 60_000,
    retry: false,
  })

export const useRetryDelivery = () =>
  useStockMutation((webhookEventId: string) =>
    send<ReplayResult>("post", `/webhooks/${webhookEventId}/retry`)
  )

export const useDismissDelivery = () =>
  useStockMutation((input: { webhookEventId: string; reason: string }) =>
    send<{ dismissed: number }>("post", `/webhooks/${input.webhookEventId}/dismiss`, { reason: input.reason })
  )

export const useLinkCandidates = (webhookEventId: string, orderNumber: string) =>
  useQuery({
    queryKey: ["ims", "shipment-stock", "link-candidates", webhookEventId, orderNumber],
    queryFn: () =>
      get<LinkCandidates>(`/webhooks/${webhookEventId}/link-candidates`, { order_number: orderNumber }),
    enabled: orderNumber.length > 0,
    retry: false,
  })

export const useLinkAwb = () =>
  useStockMutation(
    ({ webhookEventId, ...body }: { webhookEventId: string; order_number: string; shipment_id?: string; new_parcel?: boolean }) =>
      send<ReplayResult>("post", `/webhooks/${webhookEventId}/link`, { ...body, confirmed: true })
  )

export const useUnlinkAwb = () =>
  useStockMutation((input: { shipmentId: string; reason: string }) =>
    send<{ oms_box_inventory_was_reduced: boolean }>("post", `/shipments/${input.shipmentId}/unlink`, { reason: input.reason })
  )

export const useSkuRules = () =>
  useQuery({
    queryKey: ["ims", "shipment-stock", "sku-rules"],
    queryFn: () => get<{ items: SkuRule[] }>("/sku-rules").then((d) => d.items),
    retry: false,
  })

export const useApproveSkuRule = () =>
  useStockMutation(
    (body: { sku: string; components: { ims_item_id: string; units_per_sale: number; count_unit: string }[] }) =>
      send<{ sku: string }>("put", "/sku-rules", body)
  )

export const useVerifiedTable = () =>
  useQuery({
    queryKey: ["ims", "shipment-stock", "verified-table"],
    queryFn: () => get<VerifiedTablePlan>("/sku-rules/verified-table"),
    retry: false,
  })

export const useApplyVerifiedTable = () =>
  useStockMutation(() =>
    send<{ approved: string[]; failed: { sku: string; reason: string }[] }>("post", "/sku-rules/verified-table", {
      confirmed: true,
    })
  )

export const useRevokeSkuRule = () =>
  useStockMutation((sku: string) => send<{ sku: string }>("post", "/sku-rules/revoke", { sku }))
