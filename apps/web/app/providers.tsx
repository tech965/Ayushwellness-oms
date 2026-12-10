"use client"

import * as React from "react"
import { QueryClientProvider } from "@tanstack/react-query"
import { ReactQueryDevtools } from "@tanstack/react-query-devtools"
import { ThemeProvider } from "next-themes"

import { PreviewEnvironmentGuard } from "@/components/layout/preview-environment-guard"
import { TooltipProvider } from "@/components/ui/tooltip"
import { DemoProvider } from "@/lib/demo-context"
import { createQueryClient } from "@/lib/query-client"

export function Providers({ children }: { children: React.ReactNode }) {
  const [queryClient] = React.useState(createQueryClient)

  return (
    <ThemeProvider attribute="class" defaultTheme="system" enableSystem>
      <QueryClientProvider client={queryClient}>
        <PreviewEnvironmentGuard>
          {/* Mounted once at the root so the public /demo landing page
           * and the (dashboard) route group share one Demo Mode state
           * (sessionStorage-backed, see lib/demo-context.tsx). A no-op
           * wrapper -- renders children unchanged -- until "Start the
           * demo" is clicked; production/real-auth pages never see any
           * different behavior from this. */}
          <DemoProvider>
            <TooltipProvider>{children}</TooltipProvider>
          </DemoProvider>
        </PreviewEnvironmentGuard>
        {process.env.NODE_ENV === "development" && (
          <ReactQueryDevtools initialIsOpen={false} />
        )}
      </QueryClientProvider>
    </ThemeProvider>
  )
}
