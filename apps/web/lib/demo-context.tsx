"use client"

/**
 * Demo Mode state: whether it's active, and which role is currently
 * selected. Persisted in `sessionStorage` ONLY (cleared when the tab
 * closes) -- never a real JWT, never touches the real
 * `oms_access_token`/`oms_refresh_token` keys `lib/api-client.ts` uses.
 *
 * `DemoProvider` is mounted once, at the root (`app/providers.tsx`), so
 * both the public `/demo` landing page and the `(dashboard)` route group
 * share one instance. It is a no-op (renders children, nothing else)
 * whenever demo mode isn't active -- the ONLY thing that turns it on is
 * `startDemo()`, called from the "Start the demo" button.
 */

import * as React from "react"

import { AuthContext } from "@/lib/auth-context"
import { DEMO_SESSION_KEY } from "@/lib/demo-fixtures"
import { DEFAULT_DEMO_ROLE, type DemoRoleCode, getDemoRoleDef } from "@/lib/demo-roles"
import type { CurrentUser } from "@/types/auth"

const DEMO_ROLE_STORAGE_KEY = "oms_demo_role"

interface DemoContextValue {
  isActive: boolean
  role: DemoRoleCode
  startDemo: (role?: DemoRoleCode) => void
  setRole: (role: DemoRoleCode) => void
  resetDemo: () => void
  exitDemo: () => void
}

const DemoContext = React.createContext<DemoContextValue | null>(null)

function readStoredRole(): DemoRoleCode {
  if (typeof window === "undefined") return DEFAULT_DEMO_ROLE
  const stored = window.sessionStorage.getItem(DEMO_ROLE_STORAGE_KEY)
  return (stored as DemoRoleCode | null) ?? DEFAULT_DEMO_ROLE
}

function readStoredActive(): boolean {
  if (typeof window === "undefined") return false
  return window.sessionStorage.getItem(DEMO_SESSION_KEY) === "1"
}

export function DemoProvider({ children }: { children: React.ReactNode }) {
  // Lazy initial state reads sessionStorage directly (guarded for SSR,
  // where there is none) -- the same client-only-storage tradeoff
  // `AuthProvider` (lib/auth-context.tsx) already makes for the real
  // token, rather than setting state from an effect (which would cause
  // an extra render pass for no benefit: nothing above this provider
  // depends on the very first paint matching the server).
  const [isActive, setIsActive] = React.useState(readStoredActive)
  const [role, setRoleState] = React.useState<DemoRoleCode>(readStoredRole)

  const startDemo = React.useCallback((initialRole: DemoRoleCode = DEFAULT_DEMO_ROLE) => {
    window.sessionStorage.setItem(DEMO_SESSION_KEY, "1")
    window.sessionStorage.setItem(DEMO_ROLE_STORAGE_KEY, initialRole)
    setRoleState(initialRole)
    setIsActive(true)
  }, [])

  const setRole = React.useCallback((next: DemoRoleCode) => {
    window.sessionStorage.setItem(DEMO_ROLE_STORAGE_KEY, next)
    setRoleState(next)
  }, [])

  const resetDemo = React.useCallback(() => {
    window.sessionStorage.setItem(DEMO_ROLE_STORAGE_KEY, DEFAULT_DEMO_ROLE)
    setRoleState(DEFAULT_DEMO_ROLE)
  }, [])

  const exitDemo = React.useCallback(() => {
    window.sessionStorage.removeItem(DEMO_SESSION_KEY)
    window.sessionStorage.removeItem(DEMO_ROLE_STORAGE_KEY)
    setIsActive(false)
  }, [])

  const value: DemoContextValue = {
    isActive,
    role,
    startDemo,
    setRole,
    resetDemo,
    exitDemo,
  }

  return <DemoContext.Provider value={value}>{children}</DemoContext.Provider>
}

const INACTIVE_DEMO_CONTEXT: DemoContextValue = {
  isActive: false,
  role: DEFAULT_DEMO_ROLE,
  startDemo: () => {},
  setRole: () => {},
  resetDemo: () => {},
  exitDemo: () => {},
}

/** `DemoProvider` is mounted once at the real app root (`app/providers.tsx`),
 * so every real render path always has it. A component rendered in
 * isolation (e.g. a unit test that mounts `<WhatsAppButton />` directly,
 * without the app's provider tree) still needs a safe, inactive default
 * rather than a hard crash -- this never changes behavior for any real
 * page, since the real tree always provides a context value. */
export function useDemoMode(): DemoContextValue {
  const context = React.useContext(DemoContext)
  return context ?? INACTIVE_DEMO_CONTEXT
}

/** Fakes a "logged-in" user carrying the selected demo role's real
 * permission set (see `lib/demo-roles.ts`, mirroring
 * `apps/api/scripts/seed.py`'s `ROLE_PERMISSIONS`). Supplies the exact
 * same `AuthContext` the real `AuthProvider` (lib/auth-context.tsx)
 * does, so every existing `useAuth()`/`hasPermission()`/`hasRole()` call
 * site -- `SidebarNav`, `Topbar`, `RoleRedirect`, every page -- works
 * completely unmodified against this fake value, never a real session.
 * No network request is made here at all (unlike the real
 * `AuthProvider`, which calls `GET /auth/me`).
 */
export function DemoAuthProvider({ children }: { children: React.ReactNode }) {
  const { role } = useDemoMode()

  const value = React.useMemo(() => {
    const roleDef = getDemoRoleDef(role)
    const isSuperuser = roleDef.permissions === "*"
    const permissionList = isSuperuser ? [] : (roleDef.permissions as string[])
    const permissions = new Set(permissionList)

    const user: CurrentUser = {
      id: "demo-user",
      name: `Demo ${roleDef.label}`,
      email: "demo@ayushwellness-oms.test",
      phone: null,
      is_active: true,
      is_superuser: isSuperuser,
      roles: [roleDef.code],
      permissions: permissionList,
    }

    return {
      user,
      permissions,
      isLoading: false,
      hasPermission: (code: string) => isSuperuser || permissions.has(code),
      hasRole: (checkedRole: string) => user.roles.includes(checkedRole),
      logout: () => {
        // Demo "log out" just exits demo mode -- never touches the real
        // token keys or calls the real `/auth/logout`.
      },
    }
  }, [role])

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>
}
