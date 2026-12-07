import { describe, expect, it, vi } from "vitest"
import { renderHook, waitFor } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import type { ReactNode } from "react"

import { useCreateSku, useSetSkuStatus, useSkuRegistry, useSyncSkus } from "@/services/ims-skus"

const client = vi.hoisted(() => ({
  get: vi.fn().mockResolvedValue({ data: { data: { items: [] } } }),
  post: vi.fn().mockResolvedValue({ data: { data: {} } }),
  patch: vi.fn().mockResolvedValue({ data: { data: {} } }),
}))
vi.mock("@/lib/api-client", () => ({ apiClient: client }))

const wrapper = ({ children }: { children: ReactNode }) => (
  <QueryClientProvider client={new QueryClient()}>{children}</QueryClientProvider>
)

describe("SKU API paths (relative to /api/v1)", () => {
  it("calls the registered routes", async () => {
    renderHook(() => useSkuRegistry({ page: 1, page_size: 25, q: "" }), { wrapper })
    await waitFor(() => expect(client.get).toHaveBeenCalledWith("/ims/skus", { params: { page: 1, page_size: 25 } }))
    const { result } = renderHook(() => ({ create: useCreateSku(), sync: useSyncSkus(), status: useSetSkuStatus() }), { wrapper })
    await result.current.create.mutateAsync({ sku: "A", name: "n" })
    await result.current.sync.mutateAsync(undefined)
    await result.current.status.mutateAsync({ id: "7", is_active: false })
    expect(client.post.mock.calls.map((c) => c[0])).toEqual(["/ims/skus", "/ims/skus/sync"])
    expect(client.patch).toHaveBeenCalledWith("/ims/skus/7/status", { is_active: false })
  })
})
