# NimbusPost shipment sync

Imports NimbusPost shipments and tracking into the OMS. It only **reads** from
NimbusPost (`GET /v2/orders`, `GET /v2/tracking/{awb}`): it never books,
cancels, schedules pickups or changes anything there.

Source of truth for the API: <https://api-v2.nimbuspost.com/docs/reference/v2>
(the full reference and OpenAPI spec are embedded in the page source).
Code: `apps/api/app/integrations/nimbuspost/sync.py`.

## What it writes

| Written | Never written |
|---|---|
| A shipment for a matched NimbusPost AWB | Shiprocket shipments |
| New tracking scans (`source = nimbuspost_sync`) | Stock, reservations, warehouse 402 movements |
| Status, pickup / delivery / expected dates, location, courier | RTO records, orders, customers |

A stored AWB, a milestone date already set and a final status (delivered, RTO
delivered, cancelled) are never moved. Scans without a courier time are dropped.

## Matching

1. AWB.
2. NimbusPost `order_id` of a shipment imported earlier.
3. OMS order number. If the numbers differ only by a leading `#`, item SKUs and
   quantities must also match.

Skipped, with the reason and sample order numbers in the sync job:

| Reason | Meaning |
|---|---|
| `no_matching_order` | No OMS order with that number |
| `ambiguous_order_number` | Two OMS orders could match |
| `order_number_not_verified_by_items` | Number differs by `#` and items disagree |
| `awb_belongs_to_shiprocket` | The AWB is a Shiprocket shipment |
| `order_has_shiprocket_shipment` | The order has a live Shiprocket shipment |
| `order_has_other_shipment` | The order has another live shipment |
| `awb_changed` | The NimbusPost order was re-booked with a new AWB |
| `cancelled_before_import` | Cancelled before the OMS ever had it |
| `not_a_forward_order` / `no_awb` / `no_order_id` | Return order, or incomplete record |

## Settings

Set on **both** the API and the worker.

| Variable | Default | Purpose |
|---|---|---|
| `NIMBUSPOST_API_KEY`, `NIMBUSPOST_API_SECRET` | none | A `viewer` role key is enough |
| `NIMBUSPOST_SYNC_ENABLED` | `false` | Lets the worker's 10-minute schedule run it |
| `NIMBUSPOST_SYNC_LOOKBACK_DAYS` | `60` | Window of an incremental sync (order creation date) |

`SHOPIFY_LIVE_MODE` must be off. No database migration is needed. The job runs on
the `shiprocket` Celery queue.

## Rollout

1. Deploy the API, worker and web app with `NIMBUSPOST_SYNC_ENABLED` unset.
2. In a Render Shell, from `apps/api`, preview (writes nothing):
   `python scripts/preview_nimbuspost_sync.py --pages 1`
3. Check the skip reasons. Then **Integrations → NimbusPost → Sync Recent
   Shipments**.
4. Check a few shipments against the NimbusPost panel.
5. **Full Sync** for history. Each run lasts about 8 minutes (roughly 400 new
   shipments); run it again while the history shows "more pages remain".
6. Set `NIMBUSPOST_SYNC_ENABLED=true` on the worker. The schedule then finishes
   an unfinished full pass and afterwards runs incremental syncs.

## Limits

- 60 requests a minute per key; the sync paces itself and honours `Retry-After`.
- A shipment is read again only when NimbusPost's order status or update time
  changes.
- Incremental syncs do not revisit orders older than the lookback window. Run a
  Full Sync to refresh older unfinished shipments.
- Unknown, damaged and lost scans are stored but change no status.
- No OMS RTO record is created. Returned parcels are listed for receipt in IMS
  **Shipment Stock → NimbusPost returns**.
