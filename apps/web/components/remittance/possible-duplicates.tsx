"use client"

import * as React from "react"
import { TriangleAlert } from "lucide-react"
import { toast } from "sonner"

import { QueryStates } from "@/components/shared/query-states"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { getApiErrorMessage } from "@/lib/api-client"
import { formatDate, formatDateTime } from "@/lib/format"
import { rupees } from "@/lib/remittance-format"
import { cn } from "@/lib/utils"
import {
  useDuplicateDecisions,
  usePossibleDuplicates,
  useReopenDuplicate,
  useReviewDuplicate,
} from "@/services/remittance"
import type { DuplicateSide, RemittanceFilters } from "@/types/remittance"

function without(all: Record<string, string>, id: string) {
  const rest = { ...all }
  delete rest[id]
  return rest
}

function Side({ row }: { row: DuplicateSide }) {
  return (
    <span className="text-xs">
      <span className="block font-medium">
        {row.source === "api" ? "Synced" : "Uploaded"} · {rupees(row.amount)}
      </span>
      <span className="text-muted-foreground block">
        Transaction {row.transaction_id ?? "—"} · Order ref {row.order_ref ?? "—"}
      </span>
      <span className="text-muted-foreground block">
        Reference {row.reference ?? "—"} · Settled{" "}
        {row.settlement_date ? formatDate(row.settlement_date) : "—"}
      </span>
    </span>
  )
}

const DECISION_LABEL = {
  confirm_duplicate: "Duplicate (not counted)",
  keep_separate: "Counted separately",
}

/** Past decisions, each of which can be sent back to review with a reason. */
function Decisions({
  filters,
  canAdjust,
}: {
  filters: RemittanceFilters
  canAdjust: boolean
}) {
  const [reasons, setReasons] = React.useState<Record<string, string>>({})
  const rows = useDuplicateDecisions(filters, true)
  const reopen = useReopenDuplicate()

  async function send(id: string) {
    try {
      await reopen.mutateAsync({ id, reason: reasons[id].trim() })
      setReasons((all) => without(all, id))
      toast.success("Back in review. It is not counted until decided again.")
    } catch (error) {
      toast.error(getApiErrorMessage(error))
    }
  }

  return (
    <div className="space-y-1">
      <h4 className="text-sm font-semibold">Reviewed decisions</h4>
      <QueryStates
        isLoading={rows.isLoading}
        isError={rows.isError}
        error={rows.error}
        data={rows.data}
        onRetry={() => rows.refetch()}
        isEmpty={(d) => d.length === 0}
        emptyTitle="No reviewed decisions"
      >
        {(data) => (
          <div className="bg-card overflow-x-auto rounded-lg border">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Uploaded line</TableHead>
                  <TableHead>Decision</TableHead>
                  <TableHead>Reason</TableHead>
                  {canAdjust && <TableHead>Reopen</TableHead>}
                </TableRow>
              </TableHeader>
              <TableBody>
                {data.map((row) => {
                  const ready = (reasons[row.id] ?? "").trim().length >= 3
                  return (
                    <TableRow key={row.id}>
                      <TableCell>
                        <Side row={{ ...row, source: "upload" }} />
                      </TableCell>
                      <TableCell className="text-xs">
                        {DECISION_LABEL[row.decision]}
                        <span className="text-muted-foreground block">
                          {row.decided_by ?? "Unknown user"}
                          {row.decided_at ? ` · ${formatDateTime(row.decided_at)}` : ""}
                        </span>
                      </TableCell>
                      <TableCell className="text-xs whitespace-normal">
                        {row.reason ?? "—"}
                      </TableCell>
                      {canAdjust && (
                        <TableCell className="space-y-2">
                          <Input
                            aria-label="Reason for reopening"
                            placeholder="Reason (required)"
                            value={reasons[row.id] ?? ""}
                            onChange={(event) =>
                              setReasons((all) => ({
                                ...all,
                                [row.id]: event.target.value,
                              }))
                            }
                          />
                          <Button
                            size="sm"
                            variant="outline"
                            disabled={!ready || reopen.isPending}
                            onClick={() => void send(row.id)}
                          >
                            Reopen review
                          </Button>
                        </TableCell>
                      )}
                    </TableRow>
                  )
                })}
              </TableBody>
            </Table>
          </div>
        )}
      </QueryStates>
    </div>
  )
}

/** Uploaded lines held out of every total because they may repeat money already
 * counted. Nothing is deleted: a person decides each one, and can reopen it.
 */
export function PossibleDuplicates({
  filters,
  count,
  amount,
  decided,
  canAdjust,
}: {
  filters: RemittanceFilters
  count: number
  amount: string
  decided: number
  canAdjust: boolean
}) {
  const [open, setOpen] = React.useState(false)
  const [reasons, setReasons] = React.useState<Record<string, string>>({})
  const scope = {
    date_from: filters.date_from,
    date_to: filters.date_to,
    gateway: filters.gateway,
  }
  const rows = usePossibleDuplicates(scope, open && count > 0)
  const review = useReviewDuplicate()

  async function decide(id: string, decision: "keep_separate" | "confirm_duplicate") {
    try {
      await review.mutateAsync({ id, decision, reason: reasons[id].trim() })
      // A reopened line must be justified again, not reuse the last reason.
      setReasons((all) => without(all, id))
      toast.success(
        decision === "keep_separate"
          ? "The line now counts in the totals."
          : "Confirmed as a duplicate. It stays out of the totals."
      )
    } catch (error) {
      toast.error(getApiErrorMessage(error))
    }
  }

  return (
    <section
      className={cn(
        "space-y-3 rounded-lg border p-3",
        count > 0 ? "border-amber-500/50 bg-amber-500/10" : "bg-card"
      )}
      aria-label="Possible duplicates"
      data-testid="possible-duplicates"
    >
      <div className="flex flex-wrap items-center gap-3 text-sm">
        {count > 0 && (
          <TriangleAlert className="size-4 shrink-0 text-amber-700 dark:text-amber-400" />
        )}
        <span className="min-w-0 flex-1">
          {count > 0
            ? `Needs review: ${count} uploaded ${count === 1 ? "line" : "lines"} (${rupees(amount)}) may repeat a settlement already counted. Not included in any total.`
            : "No uploaded lines are waiting for duplicate review."}
          {decided > 0 &&
            ` ${decided} reviewed ${decided === 1 ? "decision" : "decisions"}.`}
        </span>
        <Button
          size="sm"
          variant="outline"
          aria-expanded={open}
          onClick={() => setOpen((value) => !value)}
        >
          {open ? "Hide" : "Review"}
        </Button>
      </div>
      {open && count > 0 && (
        <QueryStates
          isLoading={rows.isLoading}
          isError={rows.isError}
          error={rows.error}
          data={rows.data}
          onRetry={() => rows.refetch()}
          isEmpty={(d) => d.length === 0}
          emptyTitle="Nothing left to review"
        >
          {(data) => (
            <div className="bg-card overflow-x-auto rounded-lg border">
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Uploaded line</TableHead>
                    <TableHead>Looks like</TableHead>
                    <TableHead>Why</TableHead>
                    {canAdjust && <TableHead>Decision</TableHead>}
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {data.map((row) => {
                    const ready = (reasons[row.id] ?? "").trim().length >= 3
                    return (
                      <TableRow key={row.id}>
                        <TableCell>
                          <Side row={row} />
                        </TableCell>
                        <TableCell>
                          <Side row={row.resembles} />
                        </TableCell>
                        <TableCell className="text-xs whitespace-normal">
                          {row.reopened && (
                            <span className="block font-medium">Reopened</span>
                          )}
                          {row.why}
                        </TableCell>
                        {canAdjust && (
                          <TableCell className="space-y-2">
                            <Input
                              aria-label="Reason for this decision"
                              placeholder="Reason (required)"
                              value={reasons[row.id] ?? ""}
                              onChange={(event) =>
                                setReasons((all) => ({
                                  ...all,
                                  [row.id]: event.target.value,
                                }))
                              }
                            />
                            <span className="flex gap-2">
                              <Button
                                size="sm"
                                variant="outline"
                                disabled={!ready || review.isPending}
                                onClick={() => void decide(row.id, "confirm_duplicate")}
                              >
                                Duplicate
                              </Button>
                              <Button
                                size="sm"
                                variant="outline"
                                disabled={!ready || review.isPending}
                                onClick={() => void decide(row.id, "keep_separate")}
                              >
                                Count separately
                              </Button>
                            </span>
                          </TableCell>
                        )}
                      </TableRow>
                    )
                  })}
                </TableBody>
              </Table>
            </div>
          )}
        </QueryStates>
      )}
      {open && decided > 0 && <Decisions filters={scope} canAdjust={canAdjust} />}
    </section>
  )
}
