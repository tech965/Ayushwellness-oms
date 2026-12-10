import axios, { AxiosError, type InternalAxiosRequestConfig } from "axios"

import { apiConfig } from "@/lib/api-config"
import { createDemoAdapter, isDemoModeActive } from "@/lib/demo-fixtures"
import type { AccessTokenResult } from "@/types/auth"
import type { ApiErrorResponse, ApiResponse } from "@/types/api"

const ACCESS_TOKEN_STORAGE_KEY = "oms_access_token"
const REFRESH_TOKEN_STORAGE_KEY = "oms_refresh_token"

/** The IMS reports read whole snapshot tables and can take far longer than the
 * default request timeout. */
export const REPORT_TIMEOUT_MS = 90_000

/**
 * Central axios instance for all backend calls. Auth token attachment,
 * 401-triggered refresh, and error normalization are wired here so every
 * feature service (orders, customers, ...) gets it for free.
 */
export const apiClient = axios.create({
  baseURL: apiConfig.baseUrl ?? undefined,
  timeout: 15_000,
})

export function getStoredAccessToken(): string | null {
  if (typeof window === "undefined") return null
  return window.localStorage.getItem(ACCESS_TOKEN_STORAGE_KEY)
}

export function setStoredAccessToken(token: string | null): void {
  if (typeof window === "undefined") return
  if (token) {
    window.localStorage.setItem(ACCESS_TOKEN_STORAGE_KEY, token)
  } else {
    window.localStorage.removeItem(ACCESS_TOKEN_STORAGE_KEY)
  }
}

export function getStoredRefreshToken(): string | null {
  if (typeof window === "undefined") return null
  return window.localStorage.getItem(REFRESH_TOKEN_STORAGE_KEY)
}

export function setStoredRefreshToken(token: string | null): void {
  if (typeof window === "undefined") return
  if (token) {
    window.localStorage.setItem(REFRESH_TOKEN_STORAGE_KEY, token)
  } else {
    window.localStorage.removeItem(REFRESH_TOKEN_STORAGE_KEY)
  }
}

function clearStoredTokens(): void {
  setStoredAccessToken(null)
  setStoredRefreshToken(null)
}

apiClient.interceptors.request.use((config: InternalAxiosRequestConfig) => {
  // A preview with no safe API sends nothing, not even to a per-request URL.
  if (apiConfig.problem) {
    throw new Error(`Preview API is not configured. ${apiConfig.problem}`)
  }
  const token = getStoredAccessToken()
  if (token) {
    config.headers.set("Authorization", `Bearer ${token}`)
  }
  return config
})

const demoAdapter = createDemoAdapter()

// Demo Mode interception -- the actual safety guarantee (not UI-level
// filtering). Axios resolves a per-request `config.adapter`, when one is
// set, BEFORE it ever looks at `defaults.adapter` (the real XHR/fetch
// adapter that performs the network call) -- see `adapters.getAdapter`
// inside axios's own `dispatchRequest`. Setting `config.adapter` here
// means the real adapter is never resolved, let alone invoked, for any
// request made while `isDemoModeActive()` is true: every response below
// comes from `lib/demo-fixtures.ts`'s fixture registry instead. This
// runs as its own interceptor, registered separately from the one
// above, so the existing auth-token logic above is never touched.
apiClient.interceptors.request.use((config: InternalAxiosRequestConfig) => {
  if (isDemoModeActive()) {
    config.adapter = demoAdapter as unknown as InternalAxiosRequestConfig["adapter"]
  }
  return config
})

type RetriableRequestConfig = InternalAxiosRequestConfig & { _retried?: boolean }

// Coalesces concurrent 401s into a single /auth/refresh call instead of
// firing one refresh request per failed request.
let refreshInFlight: Promise<string | null> | null = null

async function refreshAccessToken(): Promise<string | null> {
  const refreshToken = getStoredRefreshToken()
  if (!refreshToken) return null

  try {
    const response = await apiClient.post<ApiResponse<AccessTokenResult>>(
      "/auth/refresh",
      {
        refresh_token: refreshToken,
      }
    )
    const accessToken = response.data.data?.access_token ?? null
    if (accessToken) setStoredAccessToken(accessToken)
    return accessToken
  } catch {
    return null
  }
}

// Only these two endpoints must be excluded from the refresh-and-retry
// flow below — retrying `/auth/login` or `/auth/refresh` itself on a 401
// would recurse into refreshing a refresh call. This used to be
// `url?.includes("/auth/")`, which also matched `/auth/me` (and would
// have matched `/auth/logout` too): every `/auth/me` call made with an
// expired access token skipped the retry entirely and failed outright,
// which `AuthProvider`'s effect treated as "not logged in" and redirected
// to `/login` — even though a perfectly valid `refresh_token` was sitting
// right there in storage. Since `/login` in turn redirects straight back
// to `/dashboard` whenever ANY token is present (it never checks
// validity), the token was never cleared either way, so the two pages
// just kept bouncing off each other, firing a fresh `/auth/me` call (and
// 401) on every hop — this is exactly what made "refresh the page after
// the 15-minute access token expires" look like a hard logout.
const NON_RETRIABLE_AUTH_ENDPOINTS = ["/auth/login", "/auth/refresh"]

apiClient.interceptors.response.use(
  (response) => response,
  async (error: AxiosError<ApiErrorResponse>) => {
    const originalRequest = error.config as RetriableRequestConfig | undefined
    const isNonRetriableAuthEndpoint = NON_RETRIABLE_AUTH_ENDPOINTS.some((endpoint) =>
      originalRequest?.url?.endsWith(endpoint)
    )

    if (
      error.response?.status === 401 &&
      originalRequest &&
      !originalRequest._retried &&
      !isNonRetriableAuthEndpoint
    ) {
      originalRequest._retried = true
      refreshInFlight ??= refreshAccessToken().finally(() => {
        refreshInFlight = null
      })
      const newAccessToken = await refreshInFlight

      if (newAccessToken) {
        originalRequest.headers.set("Authorization", `Bearer ${newAccessToken}`)
        return apiClient(originalRequest)
      }

      clearStoredTokens()
      if (typeof window !== "undefined") {
        // A full navigation, not a router push: this runs inside an axios
        // interceptor, outside any React component/render tree, so
        // useRouter() isn't available here — and a hard reload is the
        // right call anyway, to guarantee every in-memory query/auth
        // state is dropped along with the now-invalid session.
        // eslint-disable-next-line @next/next/no-location-assign-relative-destination
        window.location.assign("/login")
      }
    }

    return Promise.reject(error)
  }
)

export function getApiErrorMessage(error: unknown): string {
  if (axios.isAxiosError<ApiErrorResponse>(error)) {
    return error.response?.data?.error?.message ?? error.message
  }
  if (error instanceof Error) return error.message
  return "An unexpected error occurred."
}
