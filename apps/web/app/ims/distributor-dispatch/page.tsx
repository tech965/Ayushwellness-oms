"use client"

import * as React from "react"
import { Download, FileText, Paperclip, Plus, Upload, X } from "lucide-react"
import { toast } from "sonner"

import { ErrorNote, fmt, ItemPickerDialog, Pager, parseQty, SimpleSelect, useDebounced, WarehouseBadge, WarehouseSelect } from "@/components/ims/common"
import { PageHeader } from "@/components/shared/page-header"
import { QueryStates } from "@/components/shared/query-states"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { Textarea } from "@/components/ui/textarea"
import { getApiErrorMessage } from "@/lib/api-client"
import { useAuth } from "@/lib/auth-context"
import { formatDateTime } from "@/lib/format"
import { newIdempotencyKey } from "@/services/ims"
import {
  downloadDispatchExport,
  openDispatchInvoice,
  useAttachInvoice,
  useCreateDispatch,
  useDispatches,
  useDistributors,
} from "@/services/ims-dispatches"
import type { Dispatch } from "@/types/ims-dispatches"

import {
  type DispatchRow as Row,
  formatBytes,
  formProblem,
  STOCK_LABEL,
  INVOICE_ACCEPT,
  invoiceProblem,
  istNowLocal,
} from "./form-utils"

async function viewInvoice(id: string) {
  try {
    await openDispatchInvoice(id)
  } catch (e) {
    toast.error(getApiErrorMessage(e))
  }
}

/** "Choose file" for the invoice / challan document. */
function InvoicePicker({ file, onChange, id }: { file: File | null; onChange: (f: File | null) => void; id: string }) {
  const ref = React.useRef<HTMLInputElement>(null)
  return (
    <div className="flex flex-wrap items-center gap-2">
      <input
        ref={ref}
        id={id}
        type="file"
        accept={INVOICE_ACCEPT}
        className="sr-only"
        onChange={(e) => {
          onChange(e.target.files?.[0] ?? null)
          e.target.value = ""
        }}
      />
      <Button type="button" variant="outline" size="sm" onClick={() => ref.current?.click()}>
        <Upload className="size-4" /> {file ? "Change file" : "Upload invoice"}
      </Button>
      {file ? (
        <span className="flex min-w-0 items-center gap-1 text-sm">
          <Paperclip className="text-muted-foreground size-4 shrink-0" />
          <span className="truncate">{file.name}</span>
          <span className="text-muted-foreground text-xs">({formatBytes(file.size)})</span>
          <Button type="button" variant="ghost" size="icon" className="size-7" aria-label="Remove invoice file" onClick={() => onChange(null)}>
            <X className="size-4" />
          </Button>
        </span>
      ) : (
        <span className="text-muted-foreground text-xs">PDF, JPG, PNG or WEBP, up to 10 MB</span>
      )}
    </div>
  )
}

function DispatchForm() {
  const create = useCreateDispatch()
  const distributors = useDistributors()
  const [dispatchedAt, setDispatchedAt] = React.useState(istNowLocal)
  const [warehouse, setWarehouse] = React.useState<string>()
  const [distributor, setDistributor] = React.useState("")
  const [documentNo, setDocumentNo] = React.useState("")
  const [invoice, setInvoice] = React.useState<File | null>(null)
  const [notes, setNotes] = React.useState("")
  const [rows, setRows] = React.useState<Row[]>([])
  const [pick, setPick] = React.useState(false)
  const [key, setKey] = React.useState(newIdempotencyKey)
  const [tried, setTried] = React.useState(false)

  const problem = formProblem({ dispatchedAt, warehouse, distributor, rows, invoice })
  const fileProblem = invoiceProblem(invoice)

  function addItem(item: Row["item"], quantity?: number) {
    if (rows.some((r) => r.item.id === item.id)) {
      toast.info("That product is already in the list.")
      return
    }
    setRows((rs) => [...rs, { key: newIdempotencyKey(), item, quantity: quantity ? String(quantity) : "" }])
  }

  function change(k: string, patch: Partial<Row>) {
    setRows((rs) => rs.map((r) => (r.key === k ? { ...r, ...patch } : r)))
  }

  function save() {
    setTried(true)
    if (problem || !warehouse) return
    create.mutate(
      {
        body: {
          idempotency_key: key,
          dispatched_at: `${dispatchedAt}:00+05:30`,
          source_warehouse_id: warehouse,
          distributor_name: distributor.trim(),
          document_no: documentNo.trim() || null,
          notes: notes.trim() || null,
          lines: rows.map((r) => ({ item_id: r.item.id, quantity: parseQty(r.quantity) as number })),
        },
        invoice,
      },
      {
        onSuccess: (d) => {
          toast.success(`Dispatch to ${d.distributor_name} recorded. Stock deducted from ${d.source_warehouse.code ?? "the warehouse"}.`)
          setRows([]); setDocumentNo(""); setNotes(""); setDistributor(""); setInvoice(null)
          setDispatchedAt(istNowLocal()); setKey(newIdempotencyKey()); setTried(false)
        },
        onError: (e) => toast.error(getApiErrorMessage(e)),
      }
    )
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">Record a dispatch</CardTitle>
        <p className="text-muted-foreground text-sm">Saving removes these quantities from the source warehouse, so Stock Overview and overall stock go down. If a product has less stock than entered, nothing is saved.</p>
      </CardHeader>
      <CardContent className="space-y-4">
        <div className="grid gap-3 md:grid-cols-2">
          <div className="space-y-1">
            <Label htmlFor="dd-when">Dispatch date and time (IST)</Label>
            <Input id="dd-when" type="datetime-local" max={istNowLocal()} value={dispatchedAt} onChange={(e) => setDispatchedAt(e.target.value)} />
          </div>
          <div className="space-y-1">
            <Label>Source warehouse</Label>
            <WarehouseSelect activeOnly value={warehouse} onChange={setWarehouse} />
          </div>
          <div className="space-y-1">
            <Label htmlFor="dd-distributor">Distributor</Label>
            <Input
              id="dd-distributor"
              list="dd-distributors"
              placeholder="Pick or type a distributor name"
              maxLength={255}
              value={distributor}
              onChange={(e) => setDistributor(e.target.value)}
            />
            <datalist id="dd-distributors">
              {(distributors.data ?? []).map((d) => <option key={d.name} value={d.name} />)}
            </datalist>
          </div>
          <div className="space-y-1">
            <Label htmlFor="dd-doc">Invoice / challan number (optional)</Label>
            <Input id="dd-doc" maxLength={120} value={documentNo} onChange={(e) => setDocumentNo(e.target.value)} />
          </div>
        </div>

        <div className="space-y-1">
          <Label htmlFor="dd-invoice">Invoice / challan document (optional)</Label>
          <InvoicePicker id="dd-invoice" file={invoice} onChange={setInvoice} />
          {fileProblem && <p role="alert" className="text-destructive text-xs">{fileProblem}</p>}
        </div>

        {/* Same product selection as Stock Overview → Add / Remove stock. */}
        <div className="space-y-2">
          <Label>Products</Label>
          {rows.map((r) => (
            <div key={r.key} className="flex flex-wrap items-center gap-2 rounded-md border p-2">
              <span className="min-w-0 flex-1 text-sm font-medium">
                {r.item.name}
                {r.item.sku ? ` (${r.item.sku})` : ""}
              </span>
              <Input
                type="number"
                min={1}
                step={1}
                inputMode="numeric"
                className="w-28"
                placeholder="Quantity"
                aria-label={`Quantity for ${r.item.name}`}
                value={r.quantity}
                onChange={(e) => change(r.key, { quantity: e.target.value })}
              />
              <Button type="button" variant="ghost" size="icon" aria-label={`Remove ${r.item.name}`} onClick={() => setRows((rs) => rs.filter((x) => x.key !== r.key))}>
                <X className="size-4" />
              </Button>
            </div>
          ))}
          <Button type="button" variant="outline" className="w-full justify-start" onClick={() => setPick(true)}>
            <Plus className="size-4" /> {rows.length ? "Add another product" : "Search product or SKU…"}
          </Button>
          <ItemPickerDialog open={pick} onOpenChange={setPick} onPick={addItem} warehouseId={warehouse} kinds={["finished"]} />
        </div>

        <div className="space-y-1">
          <Label htmlFor="dd-notes">Notes (optional)</Label>
          <Textarea id="dd-notes" value={notes} onChange={(e) => setNotes(e.target.value)} />
        </div>
        {tried && problem && <p role="alert" className="text-destructive text-sm">{problem}</p>}
        <ErrorNote error={create.error} />
        <Button onClick={save} disabled={create.isPending}>
          {create.isPending ? "Saving…" : "Save dispatch record"}
        </Button>
      </CardContent>
    </Card>
  )
}

/** View the invoice, or (with write access) attach one to a record saved without it. */
function InvoiceCell({ dispatch, canWrite }: { dispatch: Dispatch; canWrite: boolean }) {
  const attach = useAttachInvoice()
  const ref = React.useRef<HTMLInputElement>(null)
  if (dispatch.invoice) {
    return (
      <Button size="sm" variant="outline" aria-label={`View invoice for ${dispatch.reference_no}`} onClick={(e) => { e.stopPropagation(); viewInvoice(dispatch.id) }}>
        <FileText className="size-4" /> View
      </Button>
    )
  }
  if (!canWrite) return <span className="text-muted-foreground text-xs">No file</span>
  return (
    <>
      <input
        ref={ref}
        type="file"
        accept={INVOICE_ACCEPT}
        className="sr-only"
        aria-label={`Upload invoice for ${dispatch.reference_no}`}
        onClick={(e) => e.stopPropagation()}
        onChange={(e) => {
          const file = e.target.files?.[0] ?? null
          e.target.value = ""
          const problem = invoiceProblem(file)
          if (!file || problem) { if (problem) toast.error(problem); return }
          attach.mutate({ id: dispatch.id, invoice: file }, {
            onSuccess: () => toast.success("Invoice uploaded."),
            onError: (err) => toast.error(getApiErrorMessage(err)),
          })
        }}
      />
      <Button size="sm" variant="ghost" disabled={attach.isPending} onClick={(e) => { e.stopPropagation(); ref.current?.click() }}>
        <Upload className="size-4" /> {attach.isPending ? "Uploading…" : "Upload"}
      </Button>
    </>
  )
}

function DispatchDetail({ dispatch, canWrite, onClose }: { dispatch: Dispatch; canWrite: boolean; onClose: () => void }) {
  return (
    <Dialog open onOpenChange={(o) => !o && onClose()}>
      <DialogContent className="sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>{dispatch.distributor_name}</DialogTitle>
          <DialogDescription>{dispatch.stock_deducted ? "Stock was deducted from this warehouse." : "Recorded before dispatches deducted stock — stock was not changed."}</DialogDescription>
        </DialogHeader>
        <dl className="grid grid-cols-[auto_1fr] items-center gap-x-4 gap-y-1.5 text-sm">
          <dt className="text-muted-foreground">Dispatched</dt><dd>{formatDateTime(dispatch.dispatched_at)}</dd>
          <dt className="text-muted-foreground">Warehouse</dt>
          <dd><WarehouseBadge code={dispatch.source_warehouse.code} name={dispatch.source_warehouse.name} /></dd>
          <dt className="text-muted-foreground">Invoice / challan no.</dt><dd>{dispatch.document_no ?? "—"}</dd>
          <dt className="text-muted-foreground">Invoice document</dt>
          <dd className="flex items-center gap-2">
            {dispatch.invoice && <span className="text-muted-foreground truncate text-xs">{dispatch.invoice.filename} · {formatBytes(dispatch.invoice.size_bytes)}</span>}
            <InvoiceCell dispatch={dispatch} canWrite={canWrite} />
          </dd>
          <dt className="text-muted-foreground">Reference</dt><dd className="font-mono text-xs">{dispatch.reference_no}</dd>
          <dt className="text-muted-foreground">Recorded by</dt>
          <dd>{dispatch.created_by ?? "—"}{dispatch.created_at ? ` · ${formatDateTime(dispatch.created_at)}` : ""}</dd>
          {dispatch.notes && (<><dt className="text-muted-foreground">Notes</dt><dd className="whitespace-pre-wrap">{dispatch.notes}</dd></>)}
        </dl>
        <div className="overflow-x-auto rounded-md border">
          <Table aria-label="Dispatched products">
            <TableHeader>
              <TableRow>
                <TableHead>#</TableHead>
                <TableHead>Product</TableHead>
                <TableHead>SKU</TableHead>
                <TableHead className="text-right">Quantity</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {dispatch.lines.map((l) => (
                <TableRow key={l.line_no}>
                  <TableCell className="text-muted-foreground">{l.line_no}</TableCell>
                  <TableCell className="whitespace-normal">{l.product_name}</TableCell>
                  <TableCell className="font-mono text-xs">{l.sku ?? "—"}</TableCell>
                  <TableCell className="text-right tabular-nums">{fmt(l.quantity)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      </DialogContent>
    </Dialog>
  )
}

function DistributorHistory({ canWrite }: { canWrite: boolean }) {
  const distributors = useDistributors()
  const [q, setQ] = React.useState("")
  const [warehouse, setWarehouse] = React.useState<string>()
  const [distributor, setDistributor] = React.useState<string>()
  const [from, setFrom] = React.useState("")
  const [to, setTo] = React.useState("")
  const [page, setPage] = React.useState(1)
  const [openId, setOpenId] = React.useState<string | null>(null)
  const [exporting, setExporting] = React.useState(false)
  const dq = useDebounced(q)
  const filters = { q: dq, warehouse_id: warehouse, distributor, date_from: from, date_to: to }
  const query = useDispatches({ ...filters, page, page_size: 25 })
  const filtered = Boolean(dq || warehouse || distributor || from || to)
  const reset = () => setPage(1)
  // Looked up from the latest list so an invoice added in the dialog shows at once.
  const open = query.data?.items.find((d) => d.id === openId) ?? null

  async function exportXlsx() {
    setExporting(true)
    try {
      await downloadDispatchExport(filters)
    } catch (e) {
      toast.error(getApiErrorMessage(e))
    } finally {
      setExporting(false)
    }
  }

  return (
    <div className="space-y-3">
      <h2 className="text-base font-semibold">Distributor history</h2>
      <div className="flex flex-wrap items-center gap-3">
        <Input className="w-64" placeholder="Search distributor, product, SKU, invoice…" value={q} onChange={(e) => { setQ(e.target.value); reset() }} />
        <div className="w-52">
          <WarehouseSelect includeAll value={warehouse} onChange={(v) => { setWarehouse(v); reset() }} />
        </div>
        <div className="w-52">
          <SimpleSelect
            allLabel="All distributors"
            value={distributor}
            onChange={(v) => { setDistributor(v); reset() }}
            options={(distributors.data ?? []).filter((d) => d.source === "dispatch").map((d) => ({ label: d.name, value: d.name }))}
          />
        </div>
        <Input type="date" className="w-40" aria-label="From date" value={from} onChange={(e) => { setFrom(e.target.value); reset() }} />
        <Input type="date" className="w-40" aria-label="To date" value={to} onChange={(e) => { setTo(e.target.value); reset() }} />
        <Button variant="outline" className="ml-auto" onClick={exportXlsx} disabled={exporting}>
          <Download className="size-4" /> {exporting ? "Exporting…" : "Export to Excel"}
        </Button>
      </div>
      <QueryStates
        isLoading={query.isLoading}
        isError={query.isError}
        error={query.error}
        data={query.data}
        onRetry={() => query.refetch()}
        isEmpty={(d) => d.items.length === 0 && !filtered}
        emptyTitle="No distributor dispatches recorded yet"
      >
        {(d) => (
          <div className="space-y-3">
            {d.items.length === 0 ? (
              <p className="text-muted-foreground rounded-md border border-dashed py-10 text-center text-sm">No dispatch matches these filters.</p>
            ) : (
              <div className="bg-card overflow-x-auto rounded-md border">
                <Table aria-label="Distributor history">
                  <TableHeader>
                    <TableRow>
                      <TableHead>Date</TableHead>
                      <TableHead>Distributor</TableHead>
                      <TableHead>Products</TableHead>
                      <TableHead className="text-right">Total qty</TableHead>
                      <TableHead>Invoice</TableHead>
                      <TableHead>Warehouse</TableHead>
                      <TableHead>Recorded by</TableHead>
                      <TableHead className="text-right" />
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {d.items.map((r) => (
                      <TableRow key={r.id} className="cursor-pointer" onClick={() => setOpenId(r.id)}>
                        <TableCell className="text-xs whitespace-nowrap">{formatDateTime(r.dispatched_at)}</TableCell>
                        <TableCell className="font-medium whitespace-normal">{r.distributor_name}</TableCell>
                        <TableCell className="max-w-72 whitespace-normal">
                          <ul className="space-y-0.5 text-xs">
                            {r.lines.map((l) => (
                              <li key={l.line_no}>
                                {l.product_name} <span className="text-muted-foreground tabular-nums">× {fmt(l.quantity)}</span>
                              </li>
                            ))}
                          </ul>
                        </TableCell>
                        <TableCell className="text-right tabular-nums">{fmt(r.total_quantity)}</TableCell>
                        <TableCell>
                          <div className="flex flex-col items-start gap-1">
                            {r.document_no && <span className="font-mono text-xs">{r.document_no}</span>}
                            <InvoiceCell dispatch={r} canWrite={canWrite} />
                          </div>
                        </TableCell>
                        <TableCell>\n                          <WarehouseBadge code={r.source_warehouse.code} name={r.source_warehouse.name} />\n                          {!r.stock_deducted && <div className="text-muted-foreground text-xs">Stock not deducted</div>}\n                        </TableCell>
                        <TableCell className="text-muted-foreground text-xs">{r.created_by ?? "—"}</TableCell>
                        <TableCell className="text-right">
                          <Button size="sm" variant="ghost" aria-label={`Details for ${r.reference_no}`} onClick={(e) => { e.stopPropagation(); setOpenId(r.id) }}>
                            Details
                          </Button>
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            )}
            <Pager page={page} pageSize={d.page_size} total={d.total_items} onPage={setPage} />
          </div>
        )}
      </QueryStates>
      {open && <DispatchDetail dispatch={open} canWrite={canWrite} onClose={() => setOpenId(null)} />}
    </div>
  )
}

export default function DistributorDispatchPage() {
  const { hasPermission } = useAuth()
  const canWrite = hasPermission("ims.stock.write")
  return (
    <div className="space-y-6">
      <PageHeader
        title="Direct Distributor Dispatch"
        description="Goods released directly to distributors from a warehouse. Each dispatch is deducted from that warehouse's stock."
        actions={<Badge variant="outline">{STOCK_LABEL}</Badge>}
      />
      {canWrite && <DispatchForm />}
      <DistributorHistory canWrite={canWrite} />
    </div>
  )
}
