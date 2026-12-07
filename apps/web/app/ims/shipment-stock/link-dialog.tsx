"use client"

import * as React from "react"
import { toast } from "sonner"

import { ErrorNote, fmt } from "@/components/ims/common"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { getApiErrorMessage } from "@/lib/api-client"
import { useLinkAwb, useLinkCandidates } from "@/services/ims-shipment-stock"
import type { CourierDelivery, LinkCandidates, LinkShipment } from "@/types/ims-shipment-stock"

const NEW = "new"

function ShipmentChoice({ row, selected, onSelect }: { row: LinkShipment; selected: boolean; onSelect: () => void }) {
  return (
    <label className={`block rounded-md border p-2 text-sm ${row.selectable ? "cursor-pointer" : "opacity-60"}`}>
      <span className="flex items-start gap-2">
        <input
          type="radio" name="link-target" className="mt-1" checked={selected} disabled={!row.selectable}
          aria-label={`Shipment ${row.reference ?? row.shipment_id}`} onChange={onSelect}
        />
        <span>
          <span className="font-medium">Shipment {row.reference ?? "—"}</span>
          <span className="text-muted-foreground block text-xs">
            AWB {row.awb ?? "none"} · {row.courier_status.replaceAll("_", " ")}
          </span>
          <span className="block text-xs">
            {row.contents.length
              ? `Contents ${row.contents_confirmed_at ? "confirmed" : "recorded"}: ${row.contents.map((c) => `${c.sku} × ${fmt(c.quantity)}`).join(", ")}`
              : "Contents not confirmed"}
          </span>
          {row.why_not && <span className="text-destructive block text-xs">{row.why_not}</span>}
          {selected && row.contents.length > 0 && (
            <span className="block text-xs font-medium text-amber-700">
              This confirmation will be removed. Confirm the contents again after linking.
            </span>
          )}
        </span>
      </span>
    </label>
  )
}

function Candidates({
  delivery,
  data,
  onClose,
}: {
  delivery: CourierDelivery
  data: LinkCandidates
  onClose: () => void
}) {
  const link = useLinkAwb()
  const [target, setTarget] = React.useState("")
  const [checked, setChecked] = React.useState(false)
  const choose = (value: string) => {
    setTarget(value)
    setChecked(false)
  }
  return (
    <div className="space-y-3">
      <div className="text-sm">
        <p className="font-medium">
          Order {data.order.order_number} · AWB {data.awb}
        </p>
        <p className="text-muted-foreground text-xs">
          Ordered: {data.order_items.map((i) => `${i.sku} × ${fmt(i.quantity)}`).join(", ") || "no items"}
        </p>
        {data.order.cancelled && <p className="text-destructive text-xs">This order is cancelled. Nothing can be linked.</p>}
      </div>
      <fieldset className="max-h-64 space-y-2 overflow-auto">
        <legend className="mb-1 text-sm font-medium">Which parcel is this AWB?</legend>
        {data.shipments.map((row) => (
          <ShipmentChoice key={row.shipment_id} row={row} selected={target === row.shipment_id} onSelect={() => choose(row.shipment_id)} />
        ))}
        {data.can_create_new && (
          <label className="flex cursor-pointer items-center gap-2 rounded-md border p-2 text-sm">
            <input type="radio" name="link-target" checked={target === NEW} aria-label="A new parcel of this order" onChange={() => choose(NEW)} />
            A new parcel of this order (none of the shipments above)
          </label>
        )}
      </fieldset>
      <Label className="flex items-center gap-2 text-sm font-normal">
        <Checkbox checked={checked} disabled={!target} onCheckedChange={(v) => setChecked(v === true)} />I checked this
        AWB against that parcel.
      </Label>
      <ErrorNote error={link.error} />
      <Button
        disabled={!target || !checked || link.isPending}
        onClick={() =>
          link.mutate(
            {
              webhookEventId: delivery.webhook_event_id,
              order_number: data.order.order_number,
              ...(target === NEW ? { new_parcel: true } : { shipment_id: target }),
            },
            {
              onSuccess: () => {
                toast.success("AWB linked. Confirm the parcel contents before any stock can move.")
                onClose()
              },
              onError: (error) => toast.error(getApiErrorMessage(error)),
            }
          )
        }
      >
        {link.isPending ? "Linking…" : "Link AWB"}
      </Button>
    </div>
  )
}

export function LinkDialog({ delivery, onClose }: { delivery: CourierDelivery; onClose: () => void }) {
  // Deliberately empty: the courier's order number is not always the OMS one.
  const [typed, setTyped] = React.useState("")
  const [order, setOrder] = React.useState("")
  const query = useLinkCandidates(delivery.webhook_event_id, order)
  return (
    <Dialog open onOpenChange={(o) => !o && onClose()}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Link AWB {delivery.awb} to a parcel</DialogTitle>
          <DialogDescription>
            Check the AWB in Shiprocket first. Linking applies its courier updates; no warehouse stock moves until the
            parcel contents are confirmed.
          </DialogDescription>
        </DialogHeader>
        <form
          className="flex items-end gap-2"
          onSubmit={(e) => {
            e.preventDefault()
            setOrder(typed.trim())
          }}
        >
          <div className="flex-1 space-y-1">
            <Label htmlFor="link-order">OMS order number</Label>
            <Input id="link-order" value={typed} maxLength={100} onChange={(e) => { setTyped(e.target.value); setOrder("") }} />
          </div>
          <Button type="submit" variant="outline" disabled={!typed.trim()}>
            Find order
          </Button>
        </form>
        {delivery.courier_order && (
          <p className="text-muted-foreground text-xs">
            The courier calls this order {delivery.courier_order}. Check it is the same order in the OMS.
          </p>
        )}
        {order && query.isLoading && <p className="text-muted-foreground text-sm">Loading shipments…</p>}
        {order && query.isError && <ErrorNote error={query.error} />}
        {order && query.data && <Candidates key={order} delivery={delivery} data={query.data} onClose={onClose} />}
      </DialogContent>
    </Dialog>
  )
}
