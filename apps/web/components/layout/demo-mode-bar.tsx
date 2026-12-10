"use client"

import * as React from "react"
import { useRouter } from "next/navigation"
import { Check, ChevronDown, RotateCcw, Sparkles } from "lucide-react"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { cn } from "@/lib/utils"
import { useDemoMode } from "@/lib/demo-context"
import { DEMO_ROLES, getDemoRoleDef } from "@/lib/demo-roles"

/** Persistent "DEMO MODE" indicator + role selector, rendered in the
 * topbar only while Demo Mode is active (see `components/layout/
 * topbar.tsx`). Switching roles here only updates `DemoAuthProvider`'s
 * fake user (`lib/demo-context.tsx`) -- no reload, no navigation away
 * from wherever the visitor currently is. The real nav/dashboard
 * permission-gating logic (`SidebarNav`, `hasPermission`) re-renders
 * against the new role completely unmodified.
 */
export function DemoModeBar() {
  const { role, setRole, exitDemo } = useDemoMode()
  const router = useRouter()
  const [open, setOpen] = React.useState(false)
  const activeRole = getDemoRoleDef(role)

  function handleReset() {
    // Fully exits demo mode (clears both sessionStorage keys), not just
    // the role -- `resetDemo()` alone left `oms_demo_mode` set, so a
    // visitor could never actually leave demo mode from the UI. Landing
    // back on /demo with demo mode truly off is also the correct state
    // for "Start the demo" to begin fresh next time.
    exitDemo()
    router.push("/demo")
  }

  return (
    <div className="flex items-center gap-2">
      <Badge
        variant="outline"
        className="border-amber-500 bg-amber-500/10 text-amber-700 dark:text-amber-400"
      >
        <Sparkles className="size-3" />
        <span className="hidden sm:inline">DEMO MODE</span>
      </Badge>

      {/* Role switcher: built on the app's existing DropdownMenu
       * primitive (same one `Topbar`'s account menu uses) rather than
       * reinventing a popover. `DropdownMenuPrimitive.Root` already
       * handles outside-click, Escape, and closing on item selection --
       * `open`/`onOpenChange` here is only so the chevron can rotate in
       * sync, nothing else is reimplemented. Selecting a role calls the
       * existing `setRole()` from `useDemoMode()` unchanged: instant,
       * no reload. */}
      <DropdownMenu open={open} onOpenChange={setOpen}>
        <DropdownMenuTrigger asChild>
          <Button
            variant="outline"
            size="sm"
            aria-label="Switch demo role"
            className="w-auto min-w-24 justify-between gap-1.5 px-2.5 sm:w-36"
          >
            <span className="truncate">{activeRole.label}</span>
            <ChevronDown
              className={cn(
                "size-3.5 shrink-0 text-muted-foreground transition-transform duration-200 motion-reduce:transition-none",
                open && "rotate-180"
              )}
            />
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent
          align="end"
          className="w-44 motion-reduce:animate-none motion-reduce:duration-0"
        >
          {DEMO_ROLES.map((r) => {
            const selected = r.code === role
            return (
              <DropdownMenuItem
                key={r.code}
                onSelect={() => setRole(r.code)}
                className={cn(
                  "min-h-10 justify-between py-2",
                  selected && "bg-primary/10 text-foreground"
                )}
              >
                {r.label}
                {selected && <Check className="size-3.5 text-primary" />}
              </DropdownMenuItem>
            )
          })}
        </DropdownMenuContent>
      </DropdownMenu>

      <Button
        variant="ghost"
        size="icon"
        className="size-8"
        title="Reset demo"
        onClick={handleReset}
      >
        <RotateCcw className="size-4" />
        <span className="sr-only">Reset demo</span>
      </Button>
    </div>
  )
}
