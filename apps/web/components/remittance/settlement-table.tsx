"use client"

import * as React from "react"

import { PaginationBar } from "@/components/shared/pagination-bar"
import { QueryStates } from "@/components/shared/query-states"
import { Badge } from "@/components/ui/badge"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { formatDateTime } from "@/lib/format"
import { rupees } from "@/lib/remittance-format"
import { useSettlementLots } from "@/services/remittance"
import type { RemittanceFilters, SettlementLot } from "@/types/remittance"

const NOT_AVAILABLE = "Not available"

/** The IST calendar date of an instant. */
const istDay = (iso: string) => formatDateTime(iso).split(",")[0]

function period(lot: SettlementLot): string {
  if (!lot.period_from || !lot.period_to) return NOT_AVAILABLE
  const from = istDay(lot.period_from)
  const to = istDay(lot.period_to)
  return from === to ? from : `${from} – ${to}`
}

/** A gateway "success" is not bank proof: the two columns are independent. */
function bankStatus(lot: SettlementLot): string {
  if (lot.bank_state === "linked") return "Confirmed in bank"
  if (lot.bank_state === "partially_linked") return "Partly confirmed"
  return lot.status === "SUCCESS" ? "Awaiting bank confirmation" : "Not yet due"
}

/** Cashfree settlements, newest first. The date range applies to the
 * settlement date (processed, or initiated while still in progress).
 */
export function SettlementTable({ filters }: { filters: RemittanceFilters }) {
  const [page, setPage] = React.useState(1)
  const lots = useSettlementLots(
    { date_from: filters.date_from, date_to: filters.date_to, gateway: filters.gateway },
    page,
    10,
    true
  )

  return (
    <section
      className="space-y-2"
      aria-label="Settlements"
      data-testid="settlement-table"
    >
      <div>
        <h3 className="text-base font-semibold">Settlements</h3>
        <p className="text-muted-foreground text-xs">
          Cashfree settlements dated inside the selected range (IST). Each amount is the
          whole settlement, so it can include money that is not from prepaid orders.
        </p>
      </div>
      <QueryStates
        isLoading={lots.isLoading}
        isError={lots.isError}
        error={lots.error}
        data={lots.data}
        onRetry={() => lots.refetch()}
        isEmpty={(d) => d.data.length === 0}
        emptyTitle="No settlements in this range"
        emptyDescription="Sync Cashfree, or upload a settlement report."
      >
        {(result) => (
          <>
            <div className="bg-card overflow-x-auto rounded-lg border">
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Initiated date</TableHead>
                    <TableHead>Transaction period</TableHead>
                    <TableHead>UTR / settlement reference</TableHead>
                    <TableHead className="text-right">Settlement amount</TableHead>
                    <TableHead>Gateway status</TableHead>
                    <TableHead>Bank reconciliation status</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {result.data.map((lot) => (
                    <TableRow key={lot.settlement_id}>
                      <TableCell>
                        {lot.initiated_on
                          ? formatDateTime(lot.initiated_on)
                          : NOT_AVAILABLE}
                      </TableCell>
                      <TableCell>
                        {period(lot)}
                        {lot.payment_lines ? (
                          <span className="text-muted-foreground block text-xs">
                            {lot.payment_lines}{" "}
                            {lot.payment_lines === 1 ? "payment" : "payments"}
                          </span>
                        ) : null}
                      </TableCell>
                      <TableCell>
                        {lot.utr ?? NOT_AVAILABLE}
                        <span className="text-muted-foreground block text-xs">
                          Settlement {lot.settlement_id}
                        </span>
                      </TableCell>
                      <TableCell className="text-right tabular-nums">
                        {lot.status !== "SUCCESS" && Number(lot.amount_settled) === 0
                          ? NOT_AVAILABLE
                          : rupees(lot.amount_settled)}
                      </TableCell>
                      <TableCell>
                        <Badge variant="outline">{lot.status ?? NOT_AVAILABLE}</Badge>
                      </TableCell>
                      <TableCell>
                        <Badge variant="outline">{bankStatus(lot)}</Badge>
                        {lot.bank_state === "partially_linked" && (
                          <span className="text-muted-foreground block text-xs">
                            {rupees(lot.bank_credited)} credited
                          </span>
                        )}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </div>
            <PaginationBar meta={result.meta} onPageChange={setPage} />
          </>
        )}
      </QueryStates>
    </section>
  )
}
