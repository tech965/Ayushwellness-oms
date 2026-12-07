"use client"

import * as React from "react"
import { toast } from "sonner"

import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { getApiErrorMessage } from "@/lib/api-client"
import {
  useRecoveryScanCsvImport,
  useRecoveryScanCsvPreview,
} from "@/services/shopify-recovery"
import type { ShopifyRecoveryScanSummary } from "@/types/shopify-recovery"

interface HistoricalCsvImportDialogProps {
  integrationId: string
  open: boolean
  onOpenChange: (open: boolean) => void
  /** Called once the import completes so the caller can start polling /
   * showing this new scan's results. */
  onImported: (scan: ShopifyRecoveryScanSummary) => void
}

/** File input -> preview (recognized columns + rows forced to
 * `needs_review`) -> import, modeled on
 * `components/remittance/upload-dialog.tsx`. No Shopify API call is ever
 * made on this path -- see `app/api/v1/endpoints/shopify_recovery.py:
 * import_csv_scan`'s own docstring -- so this is the fallback for a
 * token with `read_orders` only.
 */
export function HistoricalCsvImportDialog({
  integrationId,
  open,
  onOpenChange,
  onImported,
}: HistoricalCsvImportDialogProps) {
  const [file, setFile] = React.useState<File | null>(null)
  const [expectedStartDate, setExpectedStartDate] = React.useState("")
  const [expectedEndDate, setExpectedEndDate] = React.useState("")
  const previewMutation = useRecoveryScanCsvPreview(integrationId)
  const importMutation = useRecoveryScanCsvImport(integrationId)
  const preview = previewMutation.data

  function reset() {
    setFile(null)
    setExpectedStartDate("")
    setExpectedEndDate("")
    previewMutation.reset()
    importMutation.reset()
  }

  async function chooseFile(next: File | null) {
    setFile(next)
    importMutation.reset()
    if (!next) {
      previewMutation.reset()
      return
    }
    try {
      await previewMutation.mutateAsync(next)
    } catch (error) {
      toast.error(getApiErrorMessage(error))
    }
  }

  async function submit() {
    if (!file || !preview?.can_import) return
    try {
      const scan = await importMutation.mutateAsync({
        file,
        expectedStartDate: expectedStartDate || undefined,
        expectedEndDate: expectedEndDate || undefined,
      })
      if (scan.coverage_verified) {
        toast.success("Historical CSV import completed — full coverage verified.")
      } else {
        toast.warning(
          scan.coverage_note
            ? `Historical CSV import completed, but coverage could not be verified: ${scan.coverage_note}`
            : "Historical CSV import completed, but coverage could not be verified."
        )
      }
      onImported(scan)
      onOpenChange(false)
    } catch (error) {
      toast.error(getApiErrorMessage(error))
    }
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        onOpenChange(next)
        if (!next) reset()
      }}
    >
      <DialogContent className="max-h-[90vh] overflow-y-auto sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>Import historical CSV</DialogTitle>
          <DialogDescription>
            CSV export of Shopify orders, used as a fallback when the Shopify
            <code>read_all_orders</code> permission is not available. Nothing is imported
            until you confirm the columns below. Any row missing a field required for safe
            recovery is forced to &quot;needs review&quot; -- never &quot;confirmed
            safe&quot; -- so it still requires a human look before it can be recovered.
          </DialogDescription>
        </DialogHeader>

        <form
          className="space-y-4"
          onSubmit={(event) => {
            event.preventDefault()
            void submit()
          }}
        >
          <div className="space-y-1.5">
            <Label htmlFor="historical-csv-file">File</Label>
            <Input
              id="historical-csv-file"
              type="file"
              accept=".csv"
              onChange={(event) => void chooseFile(event.target.files?.[0] ?? null)}
            />
            {previewMutation.isPending && (
              <p className="text-muted-foreground text-xs">Reading the file…</p>
            )}
          </div>

          <div className="grid grid-cols-2 gap-3">
            <div className="space-y-1.5">
              <Label htmlFor="historical-csv-expected-start">Expected history start date</Label>
              <Input
                id="historical-csv-expected-start"
                type="date"
                value={expectedStartDate}
                max={expectedEndDate || undefined}
                onChange={(event) => setExpectedStartDate(event.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="historical-csv-expected-end">Expected history end date</Label>
              <Input
                id="historical-csv-expected-end"
                type="date"
                value={expectedEndDate}
                min={expectedStartDate || undefined}
                onChange={(event) => setExpectedEndDate(event.target.value)}
              />
            </div>
          </div>
          <p className="text-muted-foreground text-xs">
            Providing both dates lets the OMS verify this export covers your full order
            history. Leaving either blank means coverage cannot be verified, and the
            resulting scan won&apos;t allow recovery until a verified export is provided.
          </p>

          {preview && (
            <section className="space-y-3" data-testid="csv-import-preview">
              <div>
                <h4 className="text-sm font-semibold">Columns</h4>
                <p className="text-muted-foreground text-xs">
                  Recognized: {preview.headers.filter((h) => !preview.ignored.includes(h)).join(", ") || "none"}
                </p>
                {preview.ignored.length > 0 && (
                  <p className="text-muted-foreground text-xs">
                    Not used: {preview.ignored.join(", ")}
                  </p>
                )}
              </div>
              <div className="rounded-lg border p-3 text-sm">
                <p>
                  <span className="text-muted-foreground">Rows read: </span>
                  <span className="font-medium tabular-nums">{preview.total_rows}</span>
                </p>
                <p>
                  <span className="text-muted-foreground">
                    Rows forced to needs review:{" "}
                  </span>
                  <span className="font-medium tabular-nums">
                    {preview.forced_needs_review_count}
                  </span>
                </p>
              </div>
              {preview.missing.length > 0 && (
                <p className="text-xs text-amber-700 dark:text-amber-400" role="alert">
                  Missing columns: {preview.missing.join(", ")}
                </p>
              )}
              {Object.keys(preview.ambiguous).length > 0 && (
                <p className="text-xs text-amber-700 dark:text-amber-400" role="alert">
                  Ambiguous columns (rejected rather than guessed):{" "}
                  {Object.entries(preview.ambiguous)
                    .map(([field, candidates]) => `${field} (${candidates.join(", ")})`)
                    .join("; ")}
                </p>
              )}
              {preview.problems.length > 0 && (
                <ul className="text-xs text-red-700 dark:text-red-400" role="alert">
                  {preview.problems.map((p) => (
                    <li key={p}>{p}</li>
                  ))}
                </ul>
              )}
              {preview.sample_rows.length > 0 && (
                <div className="overflow-x-auto rounded-lg border">
                  <table className="w-full text-xs">
                    <thead className="bg-muted/40">
                      <tr>
                        {preview.headers.map((h) => (
                          <th key={h} className="px-2 py-1 text-left font-medium">
                            {h}
                          </th>
                        ))}
                      </tr>
                    </thead>
                    <tbody>
                      {preview.sample_rows.map((row, i) => (
                        <tr key={i} className="border-t">
                          {row.map((cell, j) => (
                            <td key={j} className="px-2 py-1">
                              {cell}
                            </td>
                          ))}
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </section>
          )}

          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>
              Cancel
            </Button>
            <Button
              type="submit"
              disabled={!file || !preview?.can_import || importMutation.isPending}
            >
              {importMutation.isPending ? "Importing…" : "Import"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}
