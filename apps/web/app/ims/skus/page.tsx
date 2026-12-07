"use client"

import * as React from "react"
import { Plus, RefreshCw } from "lucide-react"
import { toast } from "sonner"

import { ErrorNote, Pager, SimpleSelect, useDebounced } from "@/components/ims/common"
import { PageHeader } from "@/components/shared/page-header"
import { QueryStates } from "@/components/shared/query-states"
import { AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle } from "@/components/ui/alert-dialog"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { getApiErrorMessage } from "@/lib/api-client"
import { useAuth } from "@/lib/auth-context"
import { formatDateTime } from "@/lib/format"
import { useCreateSku, useSetSkuStatus, useSkuRegistry, useSyncSkus } from "@/services/ims-skus"
import type { RegistrySku } from "@/types/ims-skus"

import CatalogueVariants from "./catalogue"

const SKU_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._/-]{0,119}$/

function AddSkuDialog({ onClose }: { onClose: () => void }) {
  const create = useCreateSku()
  const [sku, setSku] = React.useState("")
  const [name, setName] = React.useState("")
  const [category, setCategory] = React.useState("")
  const code = sku.trim()
  const codeProblem = code && !SKU_PATTERN.test(code) ? "Use letters, numbers, '-', '_', '.' or '/' only, starting with a letter or number, with no spaces." : null
  const invalid = !code || Boolean(codeProblem) || !name.trim() || create.isPending

  return (
    <Dialog open onOpenChange={(o) => !o && onClose()}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Add SKU</DialogTitle>
          <DialogDescription>
            For a product that is not in the OMS catalogue. If the code already exists there, it is registered as a catalogue SKU instead.
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-3">
          <div className="space-y-1">
            <Label htmlFor="new-sku">SKU code</Label>
            <Input id="new-sku" value={sku} maxLength={120} onChange={(e) => setSku(e.target.value)} />
            {codeProblem && <p role="alert" className="text-destructive text-xs">{codeProblem}</p>}
          </div>
          <div className="space-y-1">
            <Label htmlFor="new-sku-name">Product name</Label>
            <Input id="new-sku-name" value={name} maxLength={300} onChange={(e) => setName(e.target.value)} />
          </div>
          <div className="space-y-1">
            <Label htmlFor="new-sku-category">Category (optional)</Label>
            <Input id="new-sku-category" value={category} maxLength={255} onChange={(e) => setCategory(e.target.value)} />
          </div>
          <ErrorNote error={create.error} />
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={onClose}>Cancel</Button>
          <Button
            disabled={invalid}
            onClick={() =>
              create.mutate(
                { sku: code, name: name.trim(), category: category.trim() || null },
                {
                  onSuccess: (r) => {
                    toast.success(r.matched_catalogue ? `${r.sku} is already in the catalogue and was registered from it.` : `SKU ${r.sku} added.`)
                    onClose()
                  },
                }
              )
            }
          >
            {create.isPending ? "Adding…" : "Add SKU"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

function Registry() {
  const { hasPermission } = useAuth()
  const canManage = hasPermission("ims.manage")
  const [q, setQ] = React.useState("")
  const [status, setStatus] = React.useState<string>()
  const [source, setSource] = React.useState<string>()
  const [page, setPage] = React.useState(1)
  const [adding, setAdding] = React.useState(false)
  const [confirm, setConfirm] = React.useState<RegistrySku | null>(null)
  const dq = useDebounced(q)
  const query = useSkuRegistry({ q: dq, status, source, page, page_size: 25 })
  const sync = useSyncSkus()
  const setStatusMutation = useSetSkuStatus()
  const reset = () => setPage(1)

  async function fetchSkus() {
    try {
      const r = await sync.mutateAsync()
      toast.success(`Fetched ${r.catalogue_skus} catalogue SKUs: ${r.created} added, ${r.linked} linked to manual entries, ${r.updated} updated.`)
    } catch (e) {
      toast.error(getApiErrorMessage(e))
    }
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-3">
        <Input className="w-64" placeholder="Search SKU or product…" value={q} onChange={(e) => { setQ(e.target.value); reset() }} />
        <div className="w-40">
          <SimpleSelect allLabel="All statuses" value={status} onChange={(v) => { setStatus(v); reset() }} options={[{ label: "Active", value: "active" }, { label: "Inactive", value: "inactive" }]} />
        </div>
        <div className="w-44">
          <SimpleSelect allLabel="All sources" value={source} onChange={(v) => { setSource(v); reset() }} options={[{ label: "Fetched from catalogue", value: "synced" }, { label: "Added manually", value: "manual" }]} />
        </div>
        {canManage && (
          <div className="ml-auto flex flex-wrap gap-2">
            <Button variant="outline" onClick={fetchSkus} disabled={sync.isPending}>
              <RefreshCw className={`size-4 ${sync.isPending ? "animate-spin" : ""}`} /> {sync.isPending ? "Fetching…" : "Fetch SKUs"}
            </Button>
            <Button onClick={() => setAdding(true)}>
              <Plus className="size-4" /> Add SKU
            </Button>
          </div>
        )}
      </div>
      <QueryStates
        isLoading={query.isLoading}
        isError={query.isError}
        error={query.error}
        data={query.data}
        onRetry={() => query.refetch()}
        isEmpty={(d) => d.items.length === 0 && !dq && !status && !source}
        emptyTitle="No SKUs registered yet"
        emptyDescription={canManage ? "Use Fetch SKUs to copy them from the OMS product catalogue, or add one manually." : "Ask someone with IMS management access to fetch the SKUs."}
      >
        {(d) => (
          <div className="space-y-3">
            <p className="text-muted-foreground text-xs">
              {d.summary.active} active · {d.summary.inactive} inactive
              {d.summary.last_synced_at ? ` · last fetched ${formatDateTime(d.summary.last_synced_at)}` : " · never fetched"}
            </p>
            {d.items.length === 0 ? (
              <p className="text-muted-foreground rounded-md border border-dashed py-10 text-center text-sm">No SKU matches these filters.</p>
            ) : (
              <div className="bg-card overflow-x-auto rounded-md border">
                <Table aria-label="SKU registry">
                  <TableHeader>
                    <TableRow>
                      <TableHead>SKU</TableHead>
                      <TableHead>Product</TableHead>
                      <TableHead>Source</TableHead>
                      <TableHead>Status</TableHead>
                      <TableHead>Last updated</TableHead>
                      {canManage && <TableHead className="text-right">Action</TableHead>}
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {d.items.map((r) => (
                      <TableRow key={r.id} className={r.is_active ? undefined : "opacity-70"}>
                        <TableCell className="font-mono text-xs">{r.sku}</TableCell>
                        <TableCell className="whitespace-normal">
                          <div className="font-medium">{r.name}</div>
                          {r.category && <div className="text-muted-foreground text-xs">{r.category}</div>}
                        </TableCell>
                        <TableCell>
                          <Badge variant="outline">{r.source === "manual" ? "Manual" : "Catalogue"}</Badge>
                          {r.source === "manual" && r.in_catalogue && <span className="text-muted-foreground ml-1 text-xs">also in catalogue</span>}
                        </TableCell>
                        <TableCell>
                          <Badge variant={r.is_active ? "default" : "secondary"}>{r.is_active ? "Active" : "Inactive"}</Badge>
                        </TableCell>
                        <TableCell className="text-muted-foreground text-xs">{formatDateTime(r.updated_at ?? r.created_at ?? "")}</TableCell>
                        {canManage && (
                          <TableCell className="text-right">
                            <Button size="sm" variant="outline" onClick={() => setConfirm(r)} aria-label={`${r.is_active ? "Deactivate" : "Reactivate"} ${r.sku}`}>
                              {r.is_active ? "Deactivate" : "Reactivate"}
                            </Button>
                          </TableCell>
                        )}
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

      {adding && <AddSkuDialog onClose={() => setAdding(false)} />}
      <AlertDialog open={confirm !== null} onOpenChange={(o) => !o && setConfirm(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{confirm?.is_active ? "Deactivate" : "Reactivate"} {confirm?.sku}?</AlertDialogTitle>
            <AlertDialogDescription>
              {confirm?.is_active
                ? "No new stock can be added to this SKU, and it leaves the active Stock and Delivered & RTO totals. Its stock history and orders are kept, and you can reactivate it at any time."
                : "New stock can be added to this SKU again, and it returns to the active Stock and Delivered & RTO totals."}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction
              onClick={() => {
                if (!confirm) return
                setStatusMutation.mutate(
                  { id: confirm.id, is_active: !confirm.is_active },
                  {
                    onSuccess: (r) => toast.success(`${r.sku} is now ${r.is_active ? "active" : "inactive"}.`),
                    onError: (e) => toast.error(getApiErrorMessage(e)),
                  }
                )
                setConfirm(null)
              }}
            >
              {confirm?.is_active ? "Deactivate" : "Reactivate"}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}

export default function ImsSkusPage() {
  return (
    <div className="space-y-4">
      <PageHeader title="SKU Management" description="The SKUs the IMS works with. Inactive SKUs are blocked from new stock and left out of Stock and Delivered & RTO totals; history is never removed." />
      <Tabs defaultValue="registry">
        <TabsList>
          <TabsTrigger value="registry">SKU registry</TabsTrigger>
          <TabsTrigger value="catalogue">Catalogue variants</TabsTrigger>
        </TabsList>
        <TabsContent value="registry"><Registry /></TabsContent>
        <TabsContent value="catalogue"><CatalogueVariants /></TabsContent>
      </Tabs>
    </div>
  )
}
