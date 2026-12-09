# Real courier stock movements: gaps and go-live sequence

Prepared 5 December 2026. **Courier stock automation is not live.** Nothing here
has been committed, pushed, merged, deployed, migrated on a hosted database or
activated.

It is "live" only when both proofs in section 9 exist from real parcels. Replays,
demo scripts and test results do not count.

Related: [rules and staff instructions](warehouse-402-shipment-stock.md),
[tracking-only staging runbook](../deployment/tracking-only-staging.md).

## 1. Implemented (uncommitted, on `devi-komal`)

| Requirement | State |
|---|---|
| Deduct actual confirmed contents, converted by approved SKU rules, on the courier's **pickup** scan | Built 5 December 2026 |
| NimbusPost separate return AWB attached to the original parcel, in tracking-only mode | Built 5 December 2026 (`shipment_return_awbs`) |
| Unrecognised courier wording held for review | Built |
| Movement linked to order, shipment, AWB | Built (`ims_shipment_movements` + append-only `ims_ledger`) |
| RTO Delivered alone restores nothing | Built |
| Staff receipt restores only sellable units, never more than deducted | Built; one final receipt per shipment |
| No duplicate deduction or restoration across webhook, polling, retry | Built (row locks and unique keys) |
| Split shipments / multiple AWBs | Built; per-order quantity cap |
| Hold unmatched AWB, unapproved SKU, inactive SKU, short stock | Built; shown under Courier Stock Automation |
| Shiprocket and NimbusPost | Built. NimbusPost moves stock only from signed webhooks |
| Off by default; API and worker must agree before stock moves | Built |

**Warehouse rule (9 December 2026).** Courier deductions and confirmed sellable
returns affect warehouse 402 only. The earlier "supplying warehouse" choice (and
the receiving-warehouse choice on the return form) was removed; the API refuses
any other warehouse and the screens no longer offer one. See
[the rules](warehouse-402-shipment-stock.md). The `source_warehouse_id` column
from migration `a3c5e7b9d1f2` stays (no migration change) but is no longer used.

## 2. Gaps

| # | Gap | Effect | Work (estimate) |
|---|---|---|---|
| ~~G1, G2~~ | Done locally (pickup trigger; return AWB) | Real courier payloads still unverified (G8) | - |
| G3 | Delhivery (on `main`) moves no stock | Delhivery parcels are neither deducted nor restored | **Decided: phase 2.** Its tracking on `main` is unchanged. 2-4 days plus real payload checks |
| G4 | Balance-versus-ledger check (**mandatory activation gate**, section 9a) | Drift or a bad movement goes unnoticed | Built and scheduled daily (section 11); must pass before activation |
| G5 | A return needs a courier RTO Delivered scan as well as the staff receipt | A parcel in hand without that scan cannot use the receipt form | Decide: keep (recommended) and wait or adjust by hand, or allow a manager override |
| G6 | Every AWB needs staff contents confirmation | No confirmation means no deduction (held, retried) | Process: confirm at packing, every day |
| G7 | Shiprocket scan time zone assumed IST | Wrong assumption affects eligibility | Compare one real scan with the dashboard |
| G8 | Real payloads never verified | Unrecognised status text moves nothing | Observe real events in tracking-only mode |
| G9 | Hosting is described two ways. The repo (`render.yaml` header, `apps/api/vercel.json`) says API and web run on Vercel and only the Celery worker on Render; on 9 December the owner reported that **both the API and the worker are Render services**. The live layout is unconfirmed, and the repo comments may be stale | An idle API stops reporting; the worker's retry sweep then moves nothing until the API is next active. Webhook-triggered runs still report | Confirm in the hosting dashboards where the API runs. Either way the API and the worker each need the same `IMS_SHIPMENT_STOCK_*` settings (each reports its own state). Prefer a long-lived API, or accept delayed retries |

## 3. Test state (working tree after G1 and G2)

| Run | Result |
|---|---|
| Backend, full (SQLite) | 2909 passed, 84 skipped, 3 failed. The 3 (`test_celery_db_lifecycle.py`) need a PostgreSQL login the run did not have; rerun against the local database: 3 passed. The 84 skips include the PostgreSQL tests run below |
| PostgreSQL, all `*postgres*` files, including the admin-only tests | 72 passed, 0 skipped, **1 failed**: `test_dispatch_replay_protection_has_two_independent_layers` (OMS box inventory; failed the same way before G1 and G2). **Fixed 9 December:** the test dropped the old constraint `uq_inventory_movements_variant_order_type`, which migration `7f3a9c2e5d81` replaced with the partial unique index `uq_inventory_movements_dispatch_variant_order`, so "both protections removed" never removed the index. It now drops the index (test change only; 5 passed in 4 consecutive runs against the local test database) |
| PostgreSQL, stock and courier test files | 229 passed |
| Web, IMS tests and type check | 128 passed; no type errors |
| Web, full | 913 passed before G1 and G2 |

These runs are on `devi-komal` without `main`. Repeat everything on the merged
commit. The previously failing test is fixed (see above); rerun it on the merged commit.

**Migration readiness (9 December, offline, no database connected).** One head, `f7a2c9e4b1d8`. From the hosted revision `b6d8f0a2c4e6` there are 6 pending migrations (Shopify recovery tables, IMS SKU registry, merge point, shared activation state, return AWBs). `alembic upgrade b6d8f0a2c4e6:head --sql` renders cleanly and is additive (the only `DELETE` is Alembic's own version row). The SKU registry migration is also required for the new Add product feature. Not applied anywhere hosted.

## 4. Approvals

| # | Approval | Notes |
|---|---|---|
| P1, P2 | **Given 5 December:** deduct at pickup, fix the return AWB, Delhivery in phase 2 | Local changes only |
| P3 | Commit; stop tracking the two database backups | Backups hold customer data and password hashes; see staging runbook section 2 |
| P4 | Merge `origin/main`; push; open pull request | Check first whether merging to `main` auto-deploys |
| P5 | Staging deployment and how it receives real events | Do not repoint the production webhook |
| P6 | Production database backup and migration | |
| P7 | `OMS_BOX_INVENTORY_AUTOMATION_ENABLED` in production | Default off stops today's box deduction and RTO creation. Recommended off, so there is one stock system; confirm nobody depends on the box figures |
| P8 | Production deployment in tracking-only mode | |
| P9 | SKU conversion sheet and physical count sign-off | Named owners |
| P10 | Activation | Separate, last |
| P11 | History cleanup and credential resets for the exposed backups | Can run in parallel; do not leave open |

## 5. Merge, migration, deployment, activation

1. Review the G1 and G2 changes.
2. Commit by file name (include untracked source, never a database file).
3. Remove backups from tracking in its own commit.
4. `git fetch`; if `main` moved from `d13548b`, repeat the trial merge. Merge;
   resolve the four conflicts in staging runbook section 3.
5. Verify one Alembic head `f7a2c9e4b1d8`, all tests, production build.
6. Staging per the staging runbook, all stock controls off. Run its checklist.
7. Production: back up; `alembic current` (record it); `alembic upgrade head`;
   then API and worker from the same commit; then web. All stock controls off.
8. Confirm Shiprocket webhook and NimbusPost v2 webhook (signing secret) deliver
   real events; confirm `SHOPIFY_LIVE_MODE=false` on API and worker.
9. Observe at least 2 working days: status texts, pickup scans present and timed,
   IST check, unmatched AWBs, return AWBs.
10. SKU conversions (section 6), then count (section 7), then activate (section 7).

Rollback: set `IMS_SHIPMENT_STOCK_ENABLED=false` on both and restart. Do not
downgrade migrations. Read "Before re-enabling after a pause" in the rules
document first.

### Configuration at activation (same on API and worker)

```
COURIER_TRACKING_INGESTION_ENABLED=true
OMS_BOX_INVENTORY_AUTOMATION_ENABLED=false        # per P7
SHOPIFY_LIVE_MODE=false
IMS_SHIPMENT_STOCK_ENABLED=true
IMS_SHIPMENT_STOCK_COUNT_AT=<count finished, with +05:30>
IMS_SHIPMENT_STOCK_START_AT=<not before COUNT_AT, not in the future>
IMS_SHIPMENT_STOCK_COUNT_REFERENCE=<signed count sheet number>
IMS_SHIPMENT_STOCK_TRACKING_MODE_VERIFIED=true
```

Also needed: `SHIPROCKET_WEBHOOK_SECRET`, the NimbusPost webhook secret, one
worker instance with beat, shared Redis and database. Scheduled Shiprocket
polling (`SHIPROCKET_TRACKING_SCHEDULE_ENABLED`) is a separate approval.

## 6. SKU conversion requirements

One row per SKU that can appear on an order, including combos and old SKUs still
being sold:

| Column | Rule |
|---|---|
| OMS SKU (exact text on the order line) | Active in SKU Management |
| IMS product(s) | Finished product, active; one line per kit component |
| Units per sale | Whole number, checked against the physical pack, never guessed from the name |
| Counting unit | One per product across all pack sizes |
| Verified by, date | Named person |

The inventory manager approves each on **Shipment Stock → SKU conversions**.
Target: every SKU on orders of the last 60 days. Anything missing is held.

## 7. Physical count and activation

1. Choose a time after the day's last courier pickup. Freeze dispatch, receiving
   and manual stock entries.
2. List every parcel with an AWB that has **not** been picked up. Parcels created
   in the OMS before activation are **never** deducted automatically. Preferably
   hand them over before counting; otherwise set them aside, count them as
   stock, and record their dispatch (and any return) by hand, marking each
   **handled manually**.
3. Two people count warehouse 402 by product in counting units; sellable and
   damaged separately. Recount differences.
4. Enter the approved figures in the IMS; run section 8; sign the count sheet.
5. Set the configuration; restart API and worker. Both must report within 15
   minutes; the screen must show **ON**; check the worker log too.
6. Shiprocket pickups are accepted only from **5 h 30 min after** the start time.
   An evening count with an immediate start clears this before the next day's
   pickup.
7. From the start, staff do not record these parcels' dispatches or returns by
   hand.

## 8. Balance against ledger (read-only; expected: no rows)

```sql
-- Warehouse 402 balances that differ from the ledger
WITH w AS (SELECT id FROM warehouses WHERE code = '402'),
l AS (SELECT item_id, SUM(quantity_delta) AS q FROM ims_ledger
      WHERE warehouse_id IN (SELECT id FROM w) GROUP BY item_id),
b AS (SELECT item_id, quantity AS q FROM ims_balances
      WHERE warehouse_id IN (SELECT id FROM w))
SELECT COALESCE(b.item_id, l.item_id) AS item_id, b.q AS balance, l.q AS ledger
FROM b FULL OUTER JOIN l ON l.item_id = b.item_id
WHERE COALESCE(b.q, 0) <> COALESCE(l.q, 0);

-- Shipment movements whose ledger rows do not add up to them
SELECT m.id, m.awb, m.movement_kind, m.quantity, SUM(l.quantity_delta) AS ledger
FROM ims_shipment_movements m
LEFT JOIN ims_ledger l ON l.shipment_movement_id = m.id
GROUP BY m.id, m.awb, m.movement_kind, m.quantity
HAVING COALESCE(SUM(l.quantity_delta), 0)
    <> CASE WHEN m.movement_kind = 'deduction' THEN -m.quantity ELSE m.quantity END;
```

## 9. Tests before activation, and proof of live

### 9a. Mandatory gate G4: stock reconciliation

Activation is **refused** unless all of these are true on the target database
(staging first, then production tracking-only):

1. `python scripts/check_warehouse_stock.py` exits 0 (no findings) immediately
   before activation, and its output is kept with the activation record.
2. The daily task `ims.reconcile_warehouse_stock_daily` has run at least three
   consecutive days before activation with `stock_reconciliation_ok` and no
   `stock_reconciliation_findings` or `stock_reconciliation_failed`.
3. After activation, the same check passes after the first deduction and after
   the first restoration (proofs 1 and 2).
4. Any finding after activation switches automation off until a person has
   explained it (section 11.4).

Before activation:

- All automated suites on the merged commit, including every PostgreSQL test.
- Staging: replay leaves stock unchanged; staging runbook checklist passes.
- Staging with stock on and a test count: pickup deducts once; repeat webhook and
  poll add nothing; two AWBs on one order; unknown and inactive SKU held; RTO
  Delivered changes nothing; receipt restores sellable only; second receipt
  refused; NimbusPost return under a return AWB; section 8 returns nothing.
- Production tracking-only: real pickup scans arrive with courier times.

**Proof 1, first real deduction.** Record order number, AWB, the courier pickup
event (source and time), the physical handover record, warehouse 402 balance
before and after, the movement and ledger rows, and section 8 output. Send or
refresh the event again: no second movement.

**Proof 2, first real restoration.** For a parcel with proof-1-style deduction:
courier RTO Delivered event, balance unchanged at that point, the parcel
physically in 402, the staff receipt (who, sellable, damaged), balance after, the
restoration row linked to the deduction, and section 8 output.

## 10. Timeline (estimate; depends on approvals)

| Step | Expected |
|---|---|
| Review, approvals P3-P4, commit, merge | 7-9 December |
| Staging | 10-12 December |
| Production tracking-only and observation; SKU sheet in parallel | 14-16 December |
| Count (evening) and activation | 16-17 December |
| **First real deduction** (new shipment, confirmed, picked up after the margin) | **17-18 December** |
| **First real RTO restoration** (an automatically deducted parcel must travel back; assumed 7-21 days) | **about 24 December to 8 January 2027** |

Today's local work does not move these dates much: they depend on real courier
events, SKU approval and the count. Slips if: staging cannot get real events, couriers send no usable pickup scan,
SKU approval or the count is late.

## 10. Hosted database baseline (read-only, 7 December 2026)

Aggregate counts only, read from the hosted database `ayushwellness_oms` in a
read-only transaction. Nothing was written, migrated or activated.

| Check | Result |
|---|---|
| Migration revision | `b6d8f0a2c4e6`. None of the newer migrations (SKU registry, activation state, return AWBs) is applied, so the SKU registry and activation tables do not exist |
| Warehouse 402 | 1 warehouse; 6 items hold stock, 330 units in total, none negative |
| Balance vs ledger | 0 items differ; 0 ledger rows with a broken before/after chain. 45 ledger rows (inward 270, transfers in 110, one adjustment out 50) |
| Approved SKU unit rules | 0, so no SKU can be deducted automatically yet |
| Shipment stock rows / movements | 0 / 0 |
| Duplicate SKU | 1: `AW-HM-PN-60` appears on two items. Must be merged or disambiguated before enabling that SKU |
| Item without a SKU | 1 item with 50 units has no SKU. It cannot be mapped; keep it out of automation |

### Correction (7 December 2026, later): there is no real opening balance

> **Superseded 10 December 2026:** the owner has since confirmed the count and entered real stock. See section 12.1. The history below is kept as it was.

The balances match the ledger only because the ledger is itself test data. Every
inward row on warehouse 402 is annotated "MOCK DEMO STOCK: added for UI
verification" (26-27 November), plus a "TEST SEED transfer" and its reversal.
The 330 units are not physical stock.

| Item (short id) | SKU | Units (demo) | Finding |
|---|---|---|---|
| b8e8b65d | none | 50 | "Mind & Lifestyle Balance Bundle": a Shopify bundle product with no SKU; demo stock |
| 4654bed9 | AW-BV-GM-30 | 90 | demo stock plus two transfers in |
| d1fecc9f | AW-BV-GM-60 | 15 | demo stock |
| b8ca4739 | AW-HM-PN-21 | 40 | demo stock; seed transfer reversed |
| dfe825da | AW-HM-PN-60 | 90 | demo stock |
| 052de962 | AW-HM-PN-60 | 0 | duplicate of dfe825da created 1 December (no stock, no ledger rows); keep stock on dfe825da and retire the duplicate |
| e84081cb | GTDT-BDL1 | 45 | demo stock |

Consequences: (1) automation must stay OFF; (2) before activation, a physical
count must replace the demo stock through a documented adjustment (that is an
approved production stock adjustment, not something to do automatically);
(3) `ims_unit_conversions` and `ims_sku_unit_rules` are empty, so no pack or unit
conversion is approved; none can be derived from the database, and none has been
guessed; (4) the real order volume is dominated by SKUs that have no stock row at
all (for example `AW-HM-CR-60`, `AW-HM-RG-60`, the `APM_*` sachet SKUs and
a large share of lines with an empty SKU: 82 distinct SKUs in orders against 6
stocked items). Those orders cannot be deducted until the SKUs are registered and
counted.

Needed from the business, because it exists nowhere in the repository: the
physical count per SKU, the unit of each SKU (pouch, sachet, jar, bundle
contents) and, for bundles, the component SKUs.

Rules `2026-12-06.1`: Out for Delivery (courier-timed) is the fallback deduction
trigger when no pickup scan exists; it cannot deduct twice.

## 11. Daily reconciliation (G4): scheduling, alerting, investigation

**What runs.** `ims.reconcile_warehouse_stock_daily` (module
`app/tasks/ims_reconciliation.py`) is on the existing Celery beat schedule at
02:00 UTC (07:30 IST). It calls `reconcile()` in a **read-only transaction**
(`SET TRANSACTION READ ONLY` on PostgreSQL), writes nothing and repairs nothing,
and runs whether or not stock automation is on. No new infrastructure, table or
credential is involved; it needs the worker that already runs the other tasks.
The same check is available by hand: `python scripts/check_warehouse_stock.py
[--warehouse 402]` (counts and internal ids only, exit 1 on a finding).

**What it checks (one category per kind of fault).**

| Category | Meaning |
|---|---|
| `balance_differs_from_ledger` | an item's balance is not the sum of its ledger rows |
| `negative_balances` | a balance below zero |
| `ledger_chain_breaks` | a ledger row where before + change is not after |
| `movement_ledger_mismatch` | a courier deduction/restoration whose ledger rows differ in size |
| `restored_more_than_deducted` | a parcel restored more than it was deducted |
| `deducted_twice` | two deductions for one parcel and product |

**What the report contains.** `warehouse`, `checked_at` (UTC), `ok`,
`issue_count`, `categories` (count per category), totals (`items_with_balance`,
`total_units`, `shipment_movements`) and, per finding, internal ids only (item,
ledger row, movement, shipment ids, AWB). No customer name, address, phone, email
or order contents are read or logged.

**Alerting.** The task logs `stock_reconciliation_ok` (info) or
`stock_reconciliation_findings` (**error**, with the full report) or
`stock_reconciliation_failed` (error with traceback; the task also fails). No
alert channel is built into the project. Whoever runs production must route
error-level log events with those names (and failed Celery tasks) to the
on-call person; until that is done, the daily log line must be read by hand.
A day with no `stock_reconciliation_ok` line at all means the worker or beat is
not running and is itself a finding.

**Failure handling.** A failed run (database unreachable, table missing) is
logged and raised; nothing is retried automatically and nothing is changed.
Fix the cause and run the command by hand. A missing warehouse reports `ok:
false`.

**11.4 How an operator investigates a finding.**

1. Switch automation off if it is on (`IMS_SHIPMENT_STOCK_ENABLED=false` for the
   API and worker); do not adjust stock yet.
2. Run `python scripts/check_warehouse_stock.py` and keep the output.
3. `balance_differs_from_ledger` / `negative_balances` / `ledger_chain_breaks`:
   look at the item's ledger rows (Inventory History, or `ims_ledger` by
   `item_id`) for a manual edit, an import or a failed migration. The ledger is
   append-only; the balance is the suspect.
4. `movement_ledger_mismatch` / `deducted_twice` / `restored_more_than_deducted`:
   open the movement (`ims_shipment_movements.id`) and its ledger rows
   (`ims_ledger.shipment_movement_id`), then the parcel's courier events in the
   Courier Stock Automation activity page. Decide whether the courier data or the
   OMS is wrong.
5. Correct only through a documented, approved adjustment that carries a reason;
   never edit rows. Rerun the check; automation stays off until it exits 0.

The schedule and task are local code only: they run in production only after the
reviewed change is deployed, and they have not been deployed.

## 12. Production readiness (10 December 2026)

Read-only checks on the hosted database (aggregates only; nothing written,
migrated or activated) and local verification. The owner confirmed on 10
December that the physical count of warehouse 402 is correct and entered; the
current balances are therefore treated as the approved opening stock. They were
not recounted, reset or changed. This supersedes the "no real opening balance"
finding in section 10; it does **not** approve any SKU conversion.

### 12.1 Opening stock (warehouse 402, hosted)

| Check | Result |
|---|---|
| Warehouse 402 | Present, active, an IMS warehouse |
| Items with stock | 17 of 23 stock records; 3,506 units; no negative balance |
| Balance versus ledger | Every item's balance equals the sum of its ledger rows (0 differences); `check_warehouse_stock.py` reconciliation `ok: true`; 44 ledger rows |
| Real entries | Stock-in dated 7 December (and one on 9 December: AW-SG-GM-100, 105 units) |
| Leftover demo-annotated rows | 8 ledger rows still carry mock/demo/test wording (27 November). Two **bundle items** still hold demo stock: `GTDT-BDL1` 45 units and the item with no SKU ("Mind & Lifestyle Balance Bundle") 50 units, 95 units in all. Bundles are not IMS products and are hidden from the IMS screens, but the units are demo. Four more items (`AW-BV-GM-30`, `AW-BV-GM-60`, `AW-HM-PN-21`, `AW-HM-PN-60`) have a demo-annotated row that later adjustments appear to cancel; **`AW-BV-GM-30` holds 80 units after that history, so the owner should confirm that figure is physical** |
| Missing stock records | `AW-HM-CR-21`, `AW-HM-PN-60` (the duplicate item) and `AW-HM-RG-180` hold 0; `AW-BV-GM-60` holds 0 |
| Duplicate SKU | `AW-HM-PN-60` is still on two items (neither holds stock) |
| Item without SKU | 1 (the bundle above) |

No quantity was changed. Zeroing the 95 demo bundle units would be a documented
stock adjustment and needs the owner's approval (do not use `zero_ims_stock.py`:
it zeroes everything).

### 12.2 SKU mapping (hosted)

The SKU registry exists, but there are **0 approved unit conversions**, so no
order line can be deducted. Orders in the last 60 days: 15,738 lines, 54 distinct
SKUs, **0% mapped**. Held today, by volume:

| SKU | Lines | In 402 stock? |
|---|---|---|
| `AW-HM-PN-60` | 8,919 | no (stock is held as `AW-HM-PN-180`) |
| `AW-HM-CR-60` | 4,623 | no (stock is held as `AW-HM-CR-180`) |
| `AW-HM-CR-120`, `AW-HM-PN-120` | 289, 218 | no |
| empty SKU | 278 | cannot be mapped |
| `AW-SG-GM-30` | 274 | yes |
| `AW-HM-PN-180`, `AW-HM-CR-180` | 189, 188 | yes |
| `SHJT-VJR-1` (kit) | 136 | no |
| `AW-GF-CP-30` | 121 | yes |
| others (about 40 SKUs, each under 100 lines) | | mostly pack sizes with no stock record |

Herbal Masala is about 90% of volume, and its stock is counted under the 180
pack. Business decisions needed before any of these can move stock (never assume
one sale is one unit, and never infer a pack conversion from the name):

1. For each Herbal Masala SKU (`-21`, `-60`, `-100G`, `-120`, `-150G`, `-180`,
   `-300G`), how many counting units of the stocked product leave per sale.
2. Whether the 60 and 180 packs share one stock record (they are "pack sizes of
   one product" in the IMS) and what the counting unit is.
3. Kits and bundles (`SHJT-VJR-1`, `GTDT-BDL1`): the components and quantities.
4. Pack sizes with no stock record (for example `AW-SG-GM-60/90`, `AW-GF-CP-60/90`):
   map them to a stocked product or leave them held.
5. Empty-SKU lines: staff fix the SKU on the order, or the parcel is handled manually.
6. Merge or retire the duplicate `AW-HM-PN-60` item.

### 12.3 Settings: API and worker must match

Live values could not be read from here (no hosting access); check both services.
Defaults are all off, so a service missing a setting does nothing risky.

| Setting | Required now | At activation |
|---|---|---|
| `SHIPROCKET_PICKUP_LOCATION` | `warehouse` (owner confirmed on both) | same |
| `OMS_BOX_INVENTORY_AUTOMATION_ENABLED` | `false` | `false` |
| `SHOPIFY_LIVE_MODE` | `false` | `false` |
| `COURIER_TRACKING_INGESTION_ENABLED` | `true` | `true` |
| `IMS_SHIPMENT_STOCK_ENABLED` | `false` | `true` |
| `IMS_SHIPMENT_STOCK_COUNT_AT` | empty | after the last stock entry (the latest hosted entry is 9 December), with `+05:30` |
| `IMS_SHIPMENT_STOCK_START_AT` | empty | not before `COUNT_AT`, not in the future |
| `IMS_SHIPMENT_STOCK_COUNT_REFERENCE` | empty | signed count sheet number |
| `IMS_SHIPMENT_STOCK_TRACKING_MODE_VERIFIED` | `false` | `true` |

`render.yaml` lists only the Shiprocket variables for the worker; the
`IMS_SHIPMENT_STOCK_*` and `OMS_BOX_*` settings must be added in each service's
dashboard (defaults apply until then). Warehouse 402-only enforcement is in code,
not configuration: there is no setting to change it.

### 12.4 Migrations

Hosted revision: `d2f6b8a1c4e7` (IMS SKU registry, applied since 9 December).
Repository head: `f7a2c9e4b1d8` (single head). Pending: `a1f4c7e9b3d8` (order
recovery tables), `c3a7e9f1b5d2` (merge point), `e5b1d7f3a9c4` (shared activation
state), `f7a2c9e4b1d8` (return AWBs). `alembic upgrade d2f6b8a1c4e7:head --sql`
renders cleanly and is additive. Not applied.

### 12.5 Historical orders

Activation never replays old orders: a parcel created before activation is
`not_eligible` (`created_before_activation`), a pickup scan before the start
(plus a 5 h 30 min clock margin for Shiprocket) is `not_eligible`
(`dispatched_before_start`), imported history never moves stock, and the sweep
looks only at events newer than the start time. Tests: `test_ims_activation.py`,
`test_historical_or_unproven_shipments_never_move_stock`,
`test_old_shipment_with_stored_pickup_date_is_not_eligible`.

### 12.6 Rollout sequence (each step needs its own approval)

1. Commit by file name (no database files), push, open the pull request, merge.
2. Back up the hosted database to a location outside the repository and any
   cloud-synced folder:
   `pg_dump --format=custom --file=<private folder>\oms_pre_stock_<date>.dump <hosted connection from a private env var>`;
   check it with `pg_restore --list <file>`.
3. From a trusted shell with the hosted `DATABASE_URL` set privately:
   `alembic current` (expect `d2f6b8a1c4e7`), `alembic upgrade head`,
   `alembic current` (expect `f7a2c9e4b1d8 (head)`). Do not downgrade afterwards.
4. Deploy API and worker from the same commit, then the web app. Confirm the same
   settings on both (section 12.3, all stock controls off).
5. Confirm `/health`, the `courier_controls` startup log line on both services,
   and a delivered Shiprocket webhook; observe at least 2 working days
   (tracking only): pickup scans present and timed, IST check, unmatched AWBs.
6. Approve SKU conversions (section 12.2 decisions) on Shipment Stock; confirm the
   `AW-BV-GM-30` figure and decide on the 95 demo bundle units.
7. Run `python scripts/check_warehouse_stock.py` (must exit 0), then set the
   activation settings on both services and restart; the screen must show **ON**.
8. Watch the first real pickup deduct once and the first return held for receipt
   (section 9 proofs). Rollback: `IMS_SHIPMENT_STOCK_ENABLED=false` on both.
