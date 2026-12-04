"use client"

import * as React from "react"
import { CircleSlash2, Table2 } from "lucide-react"

import { fmt } from "@/components/ims/common"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { cn } from "@/lib/utils"

/** A missing value is shown as missing, never as 0. */
export function show(value: number | null | undefined, missing = "Not recorded") {
  return value === null || value === undefined ? missing : fmt(value)
}

export function shortDate(iso: string) {
  const [y, m, d] = iso.split("-").map(Number)
  return new Date(Date.UTC(y, m - 1, d)).toLocaleDateString("en-IN", { day: "numeric", month: "short", timeZone: "UTC" })
}

export function periodLabel(p: { start: string; end: string }) {
  return p.start === p.end ? shortDate(p.start) : `${shortDate(p.start)} – ${shortDate(p.end)}`
}

const REDUCED_MOTION = "(prefers-reduced-motion: reduce)"

function subscribeMotion(onChange: () => void) {
  const query = window.matchMedia?.(REDUCED_MOTION)
  query?.addEventListener?.("change", onChange)
  return () => query?.removeEventListener?.("change", onChange)
}

/** Chart animation is off for people who ask for reduced motion. */
export function useAnimate() {
  return React.useSyncExternalStore(
    subscribeMotion,
    () => !window.matchMedia?.(REDUCED_MOTION)?.matches,
    () => false
  )
}

/** What a chart shows when it has nothing to draw. Never used for a failed
 * request (the page shows a retryable error for that). `config` marks a missing
 * setup, which is shown as a small notice rather than as missing data. */
export function ChartNotice({ title, reason, config = false, className }: { title: string; reason?: string | null; config?: boolean; className?: string }) {
  return (
    <div
      role="status"
      className={cn(
        "flex flex-col items-center justify-center gap-1.5 rounded-md border border-dashed px-4 py-8 text-center",
        config && "border-amber-500/50 bg-amber-500/5",
        className
      )}
    >
      <CircleSlash2 className="text-muted-foreground size-5" aria-hidden />
      <p className="text-sm font-medium">{title}</p>
      {reason && <p className="text-muted-foreground max-w-md text-xs">{reason}</p>}
    </div>
  )
}

export function Legend({ items }: { items: { label: string; color: string; dashed?: boolean }[] }) {
  return (
    <ul className="text-muted-foreground flex flex-wrap gap-x-4 gap-y-1 text-xs" aria-label="Chart legend">
      {items.map((i) => (
        <li key={i.label} className="flex items-center gap-1.5">
          <span
            aria-hidden
            className={cn("inline-block h-2.5 w-3 rounded-sm", i.dashed && "h-0 rounded-none border-t-2 border-dashed")}
            style={i.dashed ? { borderColor: i.color } : { background: i.color }}
          />
          {i.label}
        </li>
      ))}
    </ul>
  )
}

export function ChartTooltip({
  active,
  payload,
  label,
  unit,
}: {
  active?: boolean
  payload?: { name?: string; dataKey?: string | number; color?: string; value?: number | null }[]
  label?: string
  unit: string
}) {
  if (!active || !payload?.length) return null
  return (
    <div className="bg-popover text-popover-foreground rounded-md border px-3 py-2 text-xs shadow-md">
      <p className="mb-1 font-medium">{label}</p>
      {payload.map((p) => (
        <p key={String(p.dataKey)} className="flex items-center gap-2">
          <span aria-hidden className="size-2 rounded-full" style={{ background: p.color }} />
          <span className="text-muted-foreground">{p.name}</span>
          <span className="ml-auto pl-3 tabular-nums">
            {show(p.value)} {p.value === null || p.value === undefined ? "" : unit}
          </span>
        </p>
      ))}
    </div>
  )
}

/** Card for one chart, with an optional table view of the same numbers. */
export function ChartCard({
  title,
  description,
  table,
  actions,
  children,
  className,
}: {
  title: string
  description?: React.ReactNode
  table?: React.ReactNode
  actions?: React.ReactNode
  children: React.ReactNode
  className?: string
}) {
  const [open, setOpen] = React.useState(false)
  return (
    <Card className={cn("animate-in fade-in min-w-0 duration-300 motion-reduce:animate-none", className)}>
      <CardHeader className="gap-1">
        <div className="flex flex-wrap items-start justify-between gap-2">
          <CardTitle className="text-base font-semibold tracking-tight">
            <h2>{title}</h2>
          </CardTitle>
          <div className="flex items-center gap-2">
            {actions}
            {table ? (
              <Button
                variant="ghost"
                size="sm"
                className="text-muted-foreground h-7 gap-1.5 px-2 text-xs"
                aria-expanded={open}
                aria-label={`${open ? "Hide" : "Show"} data table for ${title}`}
                onClick={() => setOpen((v) => !v)}
              >
                <Table2 className="size-3.5" /> {open ? "Hide table" : "Table"}
              </Button>
            ) : null}
          </div>
        </div>
        {description && <CardDescription className="text-xs">{description}</CardDescription>}
      </CardHeader>
      <CardContent className="space-y-3">
        {children}
        {table && open && <div className="max-h-72 overflow-auto rounded-md border">{table}</div>}
      </CardContent>
    </Card>
  )
}

/** Ranked horizontal bars with their values written out. */
export function BarList({
  rows,
  unit,
  color = "var(--viz-magnitude)",
}: {
  rows: { key: string; label: React.ReactNode; value: number | null; emphasis?: boolean; dim?: boolean; title?: string }[]
  unit: string
  color?: string
}) {
  const max = Math.max(1, ...rows.map((r) => r.value ?? 0))
  return (
    <ul className="space-y-3">
      {rows.map((r) => (
        <li key={r.key} title={r.title} className={cn("space-y-1", r.dim && "opacity-50")}>
          <div className="flex items-baseline justify-between gap-3 text-sm">
            <span className={cn("min-w-0 truncate", r.emphasis && "font-semibold")}>{r.label}</span>
            <span className={cn("shrink-0 tabular-nums", r.value === null && "text-muted-foreground text-xs")}>
              {r.value === null ? "No record" : `${fmt(r.value)} ${unit}`}
            </span>
          </div>
          <div className="bg-muted h-2 overflow-hidden rounded-sm" aria-hidden>
            {r.value !== null && (
              <div
                className="h-full rounded-r-sm transition-[width] duration-500 motion-reduce:transition-none"
                style={{
                  width: `${Math.max(0, (r.value / max) * 100)}%`,
                  background: r.emphasis === false ? "var(--viz-magnitude-muted)" : color,
                }}
              />
            )}
          </div>
        </li>
      ))}
    </ul>
  )
}
