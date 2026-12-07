"use client"

import * as React from "react"
import { useQueryClient } from "@tanstack/react-query"
import { Plus, X } from "lucide-react"
import { toast } from "sonner"

import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { getApiErrorMessage } from "@/lib/api-client"
import { useCreateSku } from "@/services/ims-skus"

const SKU_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._/-]{0,119}$/
const CATEGORIES = ["Nutraceutical Products", "Ayurvedic Products"]

/** A new product with one or more SKU codes. All its SKUs share one stock
 * quantity, like the pack sizes of the existing products. */
export function AddProductDialog({ onClose }: { onClose: () => void }) {
  const create = useCreateSku()
  const queryClient = useQueryClient()
  const [name, setName] = React.useState("")
  const [category, setCategory] = React.useState(CATEGORIES[0])
  const [skus, setSkus] = React.useState([""])
  const [error, setError] = React.useState<string>()
  const [saving, setSaving] = React.useState(false)
  const codes = skus.map((s) => s.trim()).filter(Boolean)
  const badCode = codes.find((c) => !SKU_PATTERN.test(c))
  const invalid = !name.trim() || !codes.length || Boolean(badCode) || saving

  async function save() {
    setSaving(true)
    setError(undefined)
    let done = 0
    try {
      for (const sku of codes) {
        const r = await create.mutateAsync({ sku, name: name.trim(), category })
        if (r.matched_catalogue) toast.info(`${r.sku} already belongs to a catalogue product.`)
        done += 1
      }
      toast.success(`${name.trim()} added. Use Add / Remove stock to enter its quantity.`)
      onClose()
    } catch (e) {
      setError(`${codes[done]}: ${getApiErrorMessage(e)}`)
      setSkus(codes.slice(done)) // saved codes leave the list
    } finally {
      setSaving(false)
      queryClient.invalidateQueries({ queryKey: ["ims"] })
    }
  }

  return (
    <Dialog open onOpenChange={(o) => !o && !saving && onClose()}>
      <DialogContent className="max-h-[90vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>Add product</DialogTitle>
          <DialogDescription>For a new product. All its SKUs share one stock quantity.</DialogDescription>
        </DialogHeader>
        <div className="space-y-3">
          <div className="space-y-1">
            <Label htmlFor="new-product-name">Product name</Label>
            <Input id="new-product-name" value={name} maxLength={300} onChange={(e) => setName(e.target.value)} />
          </div>
          <div className="space-y-1">
            <Label htmlFor="new-product-category">Category</Label>
            <select
              id="new-product-category"
              className="border-input bg-background h-9 w-full rounded-md border px-3 text-sm"
              value={category}
              onChange={(e) => setCategory(e.target.value)}
            >
              {CATEGORIES.map((c) => (
                <option key={c}>{c}</option>
              ))}
            </select>
          </div>
          <div className="space-y-2">
            <Label>SKU codes</Label>
            {skus.map((sku, n) => (
              <div key={n} className="flex items-center gap-2">
                <Input
                  aria-label={`SKU ${n + 1}`}
                  value={sku}
                  maxLength={120}
                  onChange={(e) => setSkus(skus.map((s, i) => (i === n ? e.target.value : s)))}
                />
                {skus.length > 1 && (
                  <Button type="button" variant="ghost" size="icon" aria-label={`Remove SKU ${n + 1}`} onClick={() => setSkus(skus.filter((_, i) => i !== n))}>
                    <X className="size-4" />
                  </Button>
                )}
              </div>
            ))}
            <Button type="button" variant="outline" size="sm" onClick={() => setSkus([...skus, ""])}>
              <Plus className="size-4" /> Add another SKU
            </Button>
          </div>
          {badCode && (
            <p role="alert" className="text-destructive text-xs">
              {badCode}: use letters, numbers, &apos;-&apos;, &apos;_&apos;, &apos;.&apos; or &apos;/&apos; only, with no spaces.
            </p>
          )}
          {error && (
            <p role="alert" className="text-destructive text-xs">
              {error}
            </p>
          )}
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={onClose} disabled={saving}>Cancel</Button>
          <Button disabled={invalid} onClick={save}>{saving ? "Adding…" : "Add product"}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
