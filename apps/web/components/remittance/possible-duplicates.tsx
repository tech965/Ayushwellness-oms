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
import { formatDate } from "@/lib/format"
import { rupees } from "@/lib/remittance-format"
import { usePossibleDuplicates, useReviewDuplicate } from "@/services/remittance"
import type { DuplicateSide, RemittanceFilters } from "@/types/remittance"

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

/** Uploaded lines held out of every total because they may repeat money already
 * counted. Nothing is deleted: a person decides each one.
 */
export function PossibleDuplicates({
  filters,
  count,
  amount,
  canAdjust,
}: {
  filters: RemittanceFilters
  count: number
  amount: string
  canAdjust: boolean
}) {
  const [open, setOpen] = React.useState(false)
  const [reasons, setReasons] = React.useState<Record<string, string>>({})
  const rows = usePossibleDuplicates(
    {
      date_from: filters.date_from,
      date_to: filters.date_to,
      gateway: filters.gateway,
    },
    open
  )
  const review = useReviewDuplicate()

  async function decide(id: string, decision: "keep_separate" | "confirm_duplicate") {
    try {
      await review.mutateAsync({ id, decision, reason: reasons[id].trim() })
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
      className="space-y-3 rounded-lg border border-amber-500/50 bg-amber-500/10 p-3"
      aria-label="Possible duplicates"
      data-testid="possible-duplicates"
    >
      <div className="flex flex-wrap items-center gap-3 text-sm">
        <TriangleAlert className="size-4 shrink-0 text-amber-700 dark:text-amber-400" />
        <span className="min-w-0 flex-1">
          Needs review: {count} uploaded {count === 1 ? "line" : "lines"} (
          {rupees(amount)}) may repeat a settlement already counted. Not included in any
          total.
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
      {open && (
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
    </section>
  )
}
