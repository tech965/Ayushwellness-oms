import { parseQty } from "@/lib/ims-utils"
import type { ImsItem } from "@/types/ims"

export const STOCK_LABEL = "Deducts stock from the source warehouse"
export const INVOICE_ACCEPT = ".pdf,.jpg,.jpeg,.png,.webp,application/pdf,image/jpeg,image/png,image/webp"
export const MAX_INVOICE_BYTES = 10 * 1024 * 1024

export interface DispatchRow {
  key: string
  item: Pick<ImsItem, "id" | "name" | "sku">
  quantity: string
}

/** Now on an IST clock, as `YYYY-MM-DDTHH:mm` for a datetime-local input. */
export function istNowLocal(now = new Date()): string {
  return new Date(now.getTime() + 330 * 60_000).toISOString().slice(0, 16)
}

/** Why this file cannot be used as the invoice, or null. The server checks the contents too. */
export function invoiceProblem(file: File | null): string | null {
  if (!file) return null
  if (file.size === 0) return "The invoice file is empty."
  if (file.size > MAX_INVOICE_BYTES) return "The invoice file is larger than 10 MB."
  if (!/\.(pdf|jpe?g|png|webp)$/i.test(file.name)) return "Upload the invoice as a PDF, JPG, PNG or WEBP file."
  return null
}

/** The first thing stopping the form from being saved, or null. */
export function formProblem(f: {
  dispatchedAt: string
  warehouse?: string
  distributor: string
  rows: DispatchRow[]
  invoice?: File | null
}): string | null {
  if (!f.dispatchedAt) return "Enter the dispatch date and time."
  if (f.dispatchedAt > istNowLocal()) return "The dispatch date and time cannot be in the future."
  if (!f.warehouse) return "Select the source warehouse."
  if (!f.distributor.trim()) return "Enter the distributor name."
  if (f.rows.length === 0) return "Add at least one product."
  for (const r of f.rows) {
    if (parseQty(r.quantity) === null) return `${r.item.name}: quantity must be a whole number above zero.`
  }
  return invoiceProblem(f.invoice ?? null)
}

export function formatBytes(n: number): string {
  return n < 1024 * 1024 ? `${Math.max(1, Math.round(n / 1024))} KB` : `${(n / (1024 * 1024)).toFixed(1)} MB`
}
