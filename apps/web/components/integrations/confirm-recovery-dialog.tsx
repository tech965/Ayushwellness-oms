"use client"

import * as React from "react"
import { CheckCircle2, XCircle } from "lucide-react"

import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { getApiErrorMessage } from "@/lib/api-client"
import { useRecoveryExecution, useStartRecoveryExecution } from "@/services/shopify-recovery"
import type { ShopifyRecoveryExecution } from "@/types/shopify-recovery"
import { RECOVERY_CONFIRMATION_PHRASE } from "@/types/shopify-recovery"

export interface ConfirmRecoveryRow {
  external_id: string
  order_number: string | null
}

interface ConfirmRecoveryDialogProps {
  scanId: string
  open: boolean
  onOpenChange: (open: boolean) => void
  rows: ConfirmRecoveryRow[]
  /** Mirrors the server's own gate (`scan.coverage_verified`, not
   * `scopes_verified` -- see `app/api/v1/endpoints/shopify_recovery.py:
   * start_execution`, which rejects with 400 when this is `false`).
   * When `false`, "Confirm & Recover" stays disabled here too, so the
   * user is never walked all the way through typing the confirmation
   * phrase only to have the server reject it for a reason this dialog
   * could have shown up front. Defaults to `true` so a caller that
   * doesn't pass it behaves exactly as before. */
  coverageVerified?: boolean
  /** The scan's own `coverage_note` -- shown alongside the warning
   * above when `coverageVerified` is `false`. */
  coverageNote?: string | null
  /** Called once the dialog closes so the caller can clear its
   * selection and refresh the scan (mirrors
   * `components/fulfillment/bulk-ship-dialog.tsx`'s `onDone`). */
  onDone: () => void
  /** Fired with the finished execution so the caller's "Recovery
   * Status" column can reflect it -- the scan itself stores no
   * per-order recovery outcome. */
  onExecutionFinished?: (execution: ShopifyRecoveryExecution) => void
}

/** Two explicit steps before anything is written: (1) the exact ids/count
 * about to be recovered are shown and the user must type the literal
 * confirmation phrase before "Confirm & Recover" even enables, (2) only
 * then is the execution started. Server-side re-validates every id
 * against the scan's own `confirmed_safe` set and the phrase again --
 * this dialog is a deliberate UI gate, not the actual security boundary.
 * Results are always rendered per-row (processed / already present /
 * failed) -- never a single all-or-nothing outcome, matching
 * `bulk-ship-dialog.tsx`'s own convention. */
export function ConfirmRecoveryDialog({
  scanId,
  open,
  onOpenChange,
  rows,
  coverageVerified = true,
  coverageNote,
  onDone,
  onExecutionFinished,
}: ConfirmRecoveryDialogProps) {
  const [typed, setTyped] = React.useState("")
  const [executionId, setExecutionId] = React.useState<string | null>(null)
  const [startError, setStartError] = React.useState<string | null>(null)
  const startExecution = useStartRecoveryExecution(scanId)
  const executionQuery = useRecoveryExecution(executionId)
  const execution = executionQuery.data

  const phraseMatches = typed === RECOVERY_CONFIRMATION_PHRASE
  const started = executionId !== null
  const finished = Boolean(
    execution && execution.status !== "queued" && execution.status !== "running"
  )
  const notified = React.useRef<string | null>(null)

  React.useEffect(() => {
    if (!finished || !execution || notified.current === execution.id) return
    notified.current = execution.id
    onExecutionFinished?.(execution)
  }, [finished, execution, onExecutionFinished])

  function reset() {
    setTyped("")
    setExecutionId(null)
    setStartError(null)
  }

  async function confirmAndRecover() {
    if (!phraseMatches || rows.length === 0 || !coverageVerified) return
    setStartError(null)
    try {
      const result = await startExecution.mutateAsync({
        externalIds: rows.map((r) => r.external_id),
        confirmationPhrase: typed,
      })
      setExecutionId(result.id)
    } catch (error) {
      setStartError(getApiErrorMessage(error))
    }
  }

  function handleClose(nextOpen: boolean) {
    onOpenChange(nextOpen)
    if (!nextOpen) {
      const wasStarted = started
      reset()
      if (wasStarted) onDone()
    }
  }

  const byId = new Map(rows.map((r) => [r.external_id, r]))
  const failureReasonById = new Map((execution?.failures ?? []).map(([id, reason]) => [id, reason]))

  function rowStatus(externalId: string): { label: string; icon: React.ReactNode; className: string } {
    if (execution?.already_present_ids?.includes(externalId)) {
      return {
        label: "Already present — skipped",
        icon: <CheckCircle2 className="size-3.5" />,
        className: "text-muted-foreground",
      }
    }
    if (execution?.recovered_ids?.includes(externalId)) {
      return {
        label: "Recovered",
        icon: <CheckCircle2 className="size-3.5" />,
        className: "text-green-700 dark:text-green-400",
      }
    }
    if (execution?.still_missing_ids?.includes(externalId)) {
      return {
        label: failureReasonById.get(externalId) ?? "Failed — still missing",
        icon: <XCircle className="size-3.5" />,
        className: "text-destructive",
      }
    }
    return { label: "Pending", icon: null, className: "text-muted-foreground" }
  }

  return (
    <AlertDialog open={open} onOpenChange={handleClose}>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>
            {finished
              ? `Recovery finished — ${execution?.created_count ?? 0} created, ${execution?.updated_count ?? 0} updated, ${execution?.failed_count ?? 0} failed`
              : `Recover ${rows.length} missing order${rows.length === 1 ? "" : "s"}?`}
          </AlertDialogTitle>
          <AlertDialogDescription asChild>
            <div className="flex flex-col gap-3 text-left">
              {!started && (
                <>
                  <p>
                    This writes {rows.length} order{rows.length === 1 ? "" : "s"} into the
                    OMS via the normal Shopify order-upsert path. Only orders already
                    confirmed <code>confirmed_safe</code> by this scan can be selected.
                  </p>
                  {!coverageVerified && (
                    <p
                      className="text-destructive text-xs"
                      role="alert"
                      data-testid="confirm-dialog-coverage-warning"
                    >
                      This scan&apos;s historical coverage has not been verified
                      {coverageNote ? `: ${coverageNote}` : "."} Recovery cannot be confirmed
                      until coverage is verified.
                    </p>
                  )}
                  <ul
                    className="border-border max-h-40 list-disc overflow-y-auto rounded-md border p-2 pl-6 text-xs"
                    data-testid="confirm-recovery-ids"
                  >
                    {rows.map((r) => (
                      <li key={r.external_id}>
                        {r.order_number ?? r.external_id}{" "}
                        <span className="text-muted-foreground">({r.external_id})</span>
                      </li>
                    ))}
                  </ul>
                  <div className="space-y-1.5">
                    <Label htmlFor="confirm-recovery-phrase">
                      Type <strong>{RECOVERY_CONFIRMATION_PHRASE}</strong> to confirm
                    </Label>
                    <Input
                      id="confirm-recovery-phrase"
                      value={typed}
                      onChange={(event) => setTyped(event.target.value)}
                      autoComplete="off"
                      disabled={startExecution.isPending}
                    />
                  </div>
                  {startError && (
                    <p className="text-destructive text-xs" role="alert">
                      {startError}
                    </p>
                  )}
                </>
              )}

              {started && !finished && (
                <span data-testid="recovery-in-progress">Recovering selected orders…</span>
              )}

              {finished && execution && (
                <>
                  <div className="flex flex-wrap gap-3 text-xs">
                    <span className="flex items-center gap-1 text-green-700 dark:text-green-400">
                      <CheckCircle2 className="size-3.5" />
                      Created: {execution.created_count} · Updated: {execution.updated_count}
                    </span>
                    <span className="text-muted-foreground flex items-center gap-1">
                      Already present: {execution.skipped_already_present_count}
                    </span>
                    <span className="text-destructive flex items-center gap-1">
                      <XCircle className="size-3.5" />
                      Failed: {execution.failed_count}
                    </span>
                  </div>
                  <ul
                    className="border-border flex max-h-64 flex-col gap-1 overflow-y-auto rounded-md border p-2 text-xs"
                    data-testid="recovery-row-results"
                  >
                    {rows.map((r) => {
                      const status = rowStatus(r.external_id)
                      return (
                        <li key={r.external_id} className="flex items-start justify-between gap-2">
                          <span className="font-medium">
                            {byId.get(r.external_id)?.order_number ?? r.external_id}
                          </span>
                          <span className={`flex items-center gap-1 text-right ${status.className}`}>
                            {status.icon}
                            {status.label}
                          </span>
                        </li>
                      )
                    })}
                  </ul>
                  {execution.error_message && (
                    <p className="text-destructive text-xs" role="alert">
                      {execution.error_message}
                    </p>
                  )}
                </>
              )}
            </div>
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel disabled={started && !finished}>
            {finished || !started ? "Close" : "Cancel"}
          </AlertDialogCancel>
          {!started && (
            <Button
              onClick={() => void confirmAndRecover()}
              disabled={
                !phraseMatches || rows.length === 0 || startExecution.isPending || !coverageVerified
              }
            >
              {startExecution.isPending ? "Starting…" : "Confirm & Recover"}
            </Button>
          )}
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  )
}
