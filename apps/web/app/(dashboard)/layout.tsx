"use client"

import type { ReactNode } from "react"

import { AppShell } from "@/components/layout/app-shell"
import { RoleRedirect } from "@/components/layout/role-redirect"
import { SessionIdleGuard } from "@/components/layout/session-idle-guard"
import { AuthProvider } from "@/lib/auth-context"
import { DemoAuthProvider, useDemoMode } from "@/lib/demo-context"
import { SettingsProvider } from "@/lib/settings-context"

/** Demo Mode has no separate `/demo/(dashboard)/*` route tree -- every
 * real dashboard page under this group doubles as the demo experience
 * once Demo Mode is active (sessionStorage flag set by "Start the demo"
 * on the public `/demo` landing page, see lib/demo-context.tsx), via
 * this one provider swap. `RoleRedirect`/`SessionIdleGuard`/`AppShell`
 * (sidebar/topbar) and every page below stay completely unmodified in
 * BOTH branches -- only which `useAuth()` provider is mounted changes.
 * The `else` branch is exactly what this file always rendered.
 */
function DashboardAuthBoundary({ children }: { children: ReactNode }) {
  const { isActive } = useDemoMode()
  if (isActive) {
    return <DemoAuthProvider>{children}</DemoAuthProvider>
  }
  return <AuthProvider>{children}</AuthProvider>
}

export default function DashboardGroupLayout({ children }: { children: ReactNode }) {
  return (
    <DashboardAuthBoundary>
      <SettingsProvider>
        <RoleRedirect />
        <SessionIdleGuard />
        <AppShell>{children}</AppShell>
      </SettingsProvider>
    </DashboardAuthBoundary>
  )
}
