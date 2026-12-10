import { afterEach, describe, expect, it } from "vitest"
import type { AxiosAdapter } from "axios"

import { apiClient, setStoredAccessToken } from "@/lib/api-client"
import { DEMO_SESSION_KEY, resolveDemoFixture } from "@/lib/demo-fixtures"

/**
 * Proves the actual safety guarantee of Demo Mode: once the
 * `oms_demo_mode` sessionStorage flag is set, `apiClient` NEVER reaches
 * the real network adapter -- not "the UI happens to not call it," but
 * the request is intercepted at the axios `config.adapter` level before
 * `dispatchRequest` ever resolves the real one. See the interceptor
 * added in `lib/api-client.ts` and `createDemoAdapter` in this module.
 */
describe("Demo Mode network interception", () => {
  afterEach(() => {
    window.sessionStorage.removeItem(DEMO_SESSION_KEY)
    setStoredAccessToken(null)
  })

  it("never calls the real adapter while demo mode is active, for any endpoint", async () => {
    const realAdapter: AxiosAdapter = async () => {
      throw new Error("The real network adapter must never be called in demo mode.")
    }
    const originalAdapter = apiClient.defaults.adapter
    apiClient.defaults.adapter = realAdapter
    window.sessionStorage.setItem(DEMO_SESSION_KEY, "1")

    try {
      const endpoints: [string, string][] = [
        ["get", "/orders"],
        ["get", "/customers"],
        ["get", "/analytics/summary"],
        ["get", "/shipments"],
        ["get", "/payments"],
        ["get", "/some/totally/unknown/endpoint"],
      ]
      for (const [method, url] of endpoints) {
        const response =
          method === "get" ? await apiClient.get(url) : await apiClient.post(url)
        expect(response.status).toBe(200)
        expect(response.data).toBeTruthy()
      }

      // A mutation (post/patch/delete) must be acknowledged, never sent.
      const postResponse = await apiClient.post("/orders/demo-order-0001/confirm")
      expect(postResponse.status).toBe(200)
    } finally {
      apiClient.defaults.adapter = originalAdapter
    }
  })

  it("resumes calling the real adapter once demo mode is off", async () => {
    let realCalls = 0
    const realAdapter: AxiosAdapter = async () => {
      realCalls += 1
      return { data: {}, status: 200, statusText: "OK", headers: {}, config: {} as never }
    }
    const originalAdapter = apiClient.defaults.adapter
    apiClient.defaults.adapter = realAdapter

    try {
      // Demo flag is NOT set here.
      await apiClient.get("/orders")
      expect(realCalls).toBe(1)
    } finally {
      apiClient.defaults.adapter = originalAdapter
    }
  })

  it("returns a believable paginated shape for a known list endpoint", () => {
    const result = resolveDemoFixture("GET", "/orders", { page: 1, page_size: 20 }) as {
      success: boolean
      data: unknown[]
      meta: { total_items: number }
    }
    expect(result.success).toBe(true)
    expect(Array.isArray(result.data)).toBe(true)
    expect(result.data.length).toBeGreaterThan(0)
    expect(result.meta.total_items).toBeGreaterThan(0)
  })

  it("falls back to a safe, non-throwing shape for an endpoint it doesn't know", () => {
    const list = resolveDemoFixture("GET", "/totally/unknown/list", {}) as { data: unknown }
    expect(Array.isArray(list.data)).toBe(true)

    const mutation = resolveDemoFixture("POST", "/totally/unknown/action", {}) as {
      success: boolean
    }
    expect(mutation.success).toBe(true)
  })
})
