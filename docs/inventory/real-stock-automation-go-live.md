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
| G9 | **Resolved 10 December:** the web app is on Vercel and the API is a **Render** service (the deployed web build calls `https://ayushwellness-oms.onrender.com/api/v1`; that host answers `/health` with `environment: production` and identifies as a uvicorn origin behind Cloudflare). The Celery worker is a second Render service (`render.yaml`). The old comments in `render.yaml` and `apps/api/vercel.json` saying the API moved to Vercel are stale | An idle Render instance sleeps or restarts slowly on some plans | Confirm the instance type in the Render dashboard (a long-lived paid instance is recommended) |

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

> Updated 10 December: `a9d3f5b7c1e2` (below, indexes only) is now the head and is the fifth pending migration.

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

## 13. Vercel "Courier Stock Automation" page (10 December 2026)

Symptom on https://ayushwellness-oms.vercel.app/ims/shipment-stock: automation OFF
with five configuration messages, and "Something went wrong: timeout of 15000ms
exceeded" next to a 401 in the browser.

### 13.1 What the page showed was correct

The five messages are the Render API's own settings, not a Vercel problem and
not a fault. Production has none of the `IMS_SHIPMENT_STOCK_*` settings set, which
is the required state until activation is separately approved. The page is
served by Vercel, but the stock settings are read by the **API on Render**.
Local showed ON only because the local start script sets test values for that one
process (`LOCAL-TEST-ONLY`). Vercel needs no stock settings.

### 13.2 The 401 and the timeout (root cause)

* **401** is the normal expiry of the 15-minute access token (`JWT_ACCESS_TOKEN_EXPIRE=900`).
  Unauthenticated calls to every stock endpoint return `401 Missing bearer token`
  as designed, and CORS allows the Vercel origin. The browser client
  (`apps/web/lib/api-client.ts`) answers a 401 by refreshing the token and
  repeating the request, so a 401 normally shows in the network tab and then
  disappears. Authentication was not weakened or changed.
* **Timeout** is the request that is repeated: `GET /api/v1/ims/shipment-stock/activity`.
  On the live data it needed 30 seconds from a laptop (about 11 to 15 seconds of
  database time), and the browser gives up after 15. Measured on the hosted
  database (read-only; 23,190 shipments, 296,356 shipment events, 457,041 webhook
  deliveries, 1.2 GB):
  1. All 47,609 deliveries needing review (30,698 failed and 16,911 unmatched for
     Shiprocket, 5,925 failed for Shopify; almost all older than 30 days) were read
     into the application only to be counted and grouped per AWB.
  2. "Latest 50 webhook deliveries" sorted the whole table: 3.4 s (no index on `received_at`).
  3. "Latest 50 courier events" sorted the whole table: 5.2 s (no index on `created_at`).
  `/status` is fast, which is why the configuration messages appeared and only the
  activity panels failed.

### 13.3 Fixes (local, uncommitted)

| File | Change |
|---|---|
| `apps/api/app/services/courier_activity_service.py` | Review list grouped in the database; only the page and three counts leave it (`_open_groups`) |
| `apps/api/alembic/versions/a9d3f5b7c1e2_courier_page_sort_indexes.py` (new) | Two indexes, built `CONCURRENTLY`; additive. **Not applied anywhere hosted** |
| `apps/api/app/models/integration.py`, `app/models/shipment.py` | The same two indexes declared on the models |
| `apps/web/services/ims-shipment-stock.ts` | The activity call may take the report time (90 s) instead of 15 s |
| `apps/api/tests/test_courier_activity_grouping.py` (new) | Grouping, counts, paging; SQLite and PostgreSQL |
| `docs/inventory/real-stock-automation-go-live.md` | G9 and this section |

Without the migration the page still works (code change and 90 s limit) but is
slower; with it, the two sorts become index reads. Deploying the code first is
safe: the new code checks that its tables exist and reports "run migrations"
instead of failing.

### 13.4 Environment variables by service (values never recorded here)

`=` means API and worker must hold the identical value (each reports a fingerprint
to the database and stock does not move unless they agree).

| Variable | Vercel (web) | Render API | Render worker | Now | At activation |
|---|---|---|---|---|---|
| `NEXT_PUBLIC_API_URL` | **yes** (build time; currently the Render API) | - | - | set | same; changing it needs a redeploy |
| `NEXT_PUBLIC_PREVIEW_API_HOST` | previews only | - | - | n/a | n/a |
| `DATABASE_URL` | - | yes | yes = same database | set | same |
| `REDIS_URL` | - | yes | yes | set | same |
| `JWT_SECRET` | - | yes | yes | set | same |
| `CORS_ORIGINS` (must include the Vercel origin) | - | yes (preflight checked OK) | - | set | same |
| `SHIPROCKET_PICKUP_LOCATION` | - | `warehouse` | `warehouse` | owner confirmed on both | same |
| `SHIPROCKET_EMAIL`, `SHIPROCKET_PASSWORD` | - | yes | yes | set | same |
| `SHIPROCKET_WEBHOOK_SECRET` | - | yes | yes | set | same |
| NimbusPost webhook secret | - | yes | yes | set | same |
| `COURIER_TRACKING_INGESTION_ENABLED` | - | `true` = | `true` = | on (page shows ON) | `true` |
| `SHOPIFY_LIVE_MODE` | - | `false` = | `false` = | verify | `false` |
| `OMS_BOX_INVENTORY_AUTOMATION_ENABLED` | - | `false` = | `false` = | off (page shows OFF) | `false` |
| `IMS_SHIPMENT_STOCK_ENABLED` | - | `false` | `false` | unset (default false) | `true` = |
| `IMS_SHIPMENT_STOCK_COUNT_AT` | - | empty | empty | unset | the real count time, `+05:30`, after the last stock entry = |
| `IMS_SHIPMENT_STOCK_START_AT` | - | empty | empty | unset | not before COUNT_AT, not in the future = |
| `IMS_SHIPMENT_STOCK_COUNT_REFERENCE` | - | empty | empty | unset | the signed count sheet number = |
| `IMS_SHIPMENT_STOCK_TRACKING_MODE_VERIFIED` | - | `false` | `false` | unset | `true` after the tracking-only observation = |
| `SHIPROCKET_TRACKING_SCHEDULE_ENABLED` | - | - | separate approval | unset | separate |

Missing today and not needed until activation: the five `IMS_SHIPMENT_STOCK_*`
settings (they belong on the Render **API and worker**, never Vercel). Do not set
them to invented values: the count time, the signed count reference, the start time
and the tracking-verification approval must come from the people who did those things.

### 13.5 Architecture verified

| Item | Finding | How verified |
|---|---|---|
| Frontend API URL | `https://ayushwellness-oms.onrender.com/api/v1` | Read from the public Vercel JavaScript |
| API target | Render (uvicorn behind Cloudflare), `environment: production` | `/health` response and headers |
| Worker target | Render worker service per `render.yaml` | Not observable from outside: check the Render dashboard |
| Database | The hosted `ayushwellness_oms` PostgreSQL I read; its newest webhook was 1.5 minutes old and 2,790 arrived in 24 hours, so the live API writes to it | Read-only timestamps (no credentials or rows printed) |
| API version | Runs the new code (the `COUNT_AT` message exists only in it) | Page content |
| Worker version / same settings | Unknown | Render dashboard: Events, Environment, `courier_controls` log line |
| Database schema | At `d2f6b8a1c4e7`; five migrations pending including `a9d3f5b7c1e2` | Read-only |

### 13.6 Manual actions needed (nothing was changed on any hosted service)

1. Review and commit the changes above, then push (your approval).
2. Back up the hosted database (outside the repository), then, from a trusted
   shell with the hosted `DATABASE_URL` set privately: `alembic upgrade head`.
   Expect `a9d3f5b7c1e2` among the five migrations; the index builds do not block
   writes. If one is interrupted, drop the invalid index and run it again.
3. Redeploy the **Render API and worker** from the same commit. Vercel needs a
   new deployment only for the web change (activity timeout); its variables stay as they are.
4. Leave every `IMS_SHIPMENT_STOCK_*` setting and `OMS_BOX_INVENTORY_AUTOMATION_ENABLED` off.

### 13.7 Verification after deployment

1. Open the page with a fresh sign-in: the Activity tab loads without "Something
   went wrong" in well under 15 seconds, and still says automation is OFF with the
   five messages (that is correct until activation).
2. Network tab: `/status` and `/activity` return 200. A single earlier 401 followed
   by a 200 refresh is normal after 15 minutes idle.
3. `/health` returns `production`; the Render API and worker logs show
   `courier_controls` with `warehouse_402_stock_enabled: false` and
   `oms_box_inventory: false`.
4. Read-only SQL: both indexes exist and are valid
   (`select indexname from pg_indexes where indexname in ('ix_webhook_events_received_at_id','ix_shipment_events_created_at_event_timestamp')`).

### 13.8 Remaining blockers

* Section 12 (SKU conversions, demo stock, physical count reference, approvals) is unchanged.
* 47,609 historical deliveries sit in "needs review" (mostly failures older than
  30 days from database errors and unmatched Shiprocket orders). Decide whether
  staff should dismiss that backlog; I did not touch it.
* The worker's deployed version and settings could not be verified from here.

## 14. Simplified Courier Stock Automation page and Inventory History (10 December 2026)

The page now has three tabs: **Overview**, **Inventory History** and **More**.

* **Overview**: one summary box. Three ON/OFF switches (courier tracking, Warehouse 402
  stock automation, OMS box inventory automation) as the server reports them, and
  the totals: units deducted, units added back through RTO, and (only when there is
  one) returned parcels waiting to be received. No configuration messages, no
  environment-variable names and no review queues. If automation is off it says
  only that stock is not being updated automatically yet.
* **Inventory History**: one chronological table of what actually moved in Warehouse
  402 (date, order, AWB, product, SKU, movement, quantity, warehouse, courier).
  Deductions are shown as negative "Deduction", confirmed RTO receipts as positive
  "RTO Addition". Filters: movement type, IST date range, and search by order, AWB,
  product or SKU. Paging, filtering and totals run on the server.
* **More**: the existing tools, unchanged, moved out of the main view: SKU
  conversions, Parcels, NimbusPost returns, Needs attention (the review queues) and
  Courier health. No backend rule was changed.

Data source: the existing IMS ledger rows written by courier shipments
(`GET /ims/shipment-stock/history`, extended with `kind`, `date_from`, `date_to`,
product / SKU search, courier and totals; new `GET /ims/shipment-stock/summary`).
Both are read-only, need `ims.read`, and list warehouse 402 only. A courier
status alone never creates a row: an RTO Delivered scan appears only after staff
have recorded the received quantity. Rows whose order number or AWB contains
TEST or DEMO are labelled "Test" and counted in the summary note; nothing is hidden.

Not in this list: a NimbusPost return that was never deducted is restocked by a
manager's reconcile decision as an ordinary IMS adjustment; it appears in the
IMS stock adjustments, not here.

## 15. Today's OFD and RTO Delivered shipments (10 December 2026)

Inventory History has three views: **All inventory movements** (the ledger, as
before), **Today's OFD shipments** and **Today's RTO Delivered shipments**.

The two "today" views (`GET /ims/shipment-stock/courier-day?status=ofd|rto_delivered`)
list every Shiprocket and NimbusPost shipment with that courier scan on the current
IST day (00:00 to 24:00 IST, on the courier's scan time, not the receipt time), one
row per AWB with the latest relevant status and both scan times. Separate AWBs of
one order stay separate rows. Each row shows the order's products, SKUs and ordered
quantities, the warehouse 402 stock actually deducted and actually added back for
that shipment, and its stock state (no movement, deducted, RTO awaiting receipt, RTO
added back, ...), with labels for unmapped SKUs, lines without a SKU and multi-parcel
orders. Courier status never implies a movement. Deliveries for AWBs the OMS does not
know are listed below the table from the webhook log (identifiers, status, time only).

The summary box adds today's OFD shipments, today's RTO Delivered shipments (distinct
shipments) and today's actual stock deductions and RTO additions (ledger rows written today).

"RTO OFD" (a return out for delivery to the seller) is a different courier status and
is not counted as Out for Delivery. Shiprocket scans stored before naive times were
read as IST can sit 5 h 30 min off; recent scans are read as IST.

Hosted check, read-only, 10 December (IST): 123 Shiprocket OFD events on 123
shipments, 6 RTO DELIVERED events on 6 shipments, no NimbusPost events; 129 unique
AWBs, none with both statuses; 0 deductions and 0 RTO additions (automation off);
125 rows with SKUs without an approved conversion, 4 with a line without SKU, 4 on
multi-parcel orders; 3 courier deliveries (2 OFD, 1 RTO Delivered) for AWBs the OMS
does not have. The unmatched lookup reads the webhook log by receipt time and is
faster once migration `a9d3f5b7c1e2` (index on `received_at`) is applied.

## 16. Expected units and the verified SKU table (10 December 2026)

* **Inventory History opens on "Today's shipments"** (OFD and RTO Delivered together),
  with views for OFD only, RTO Delivered only and All inventory movements. "All
  inventory movements" is empty on production because automation is off: no stock
  has been moved there yet, and the page now says so.
* **Expected units** per shipment come automatically from the order's SKUs and the
  business-verified SKU table (`ims_shopify_delivered.PRODUCTS`, approved 2 Dec 2026,
  the same table as the Delivered & RTO report). They are shown, never applied.
  Hosted, today: 127 of 131 shipments have expected units (Paan 69 and Gutka 57
  Outers, plus a few Bottles and Jars on OFD; 4 + 2 Outers on RTO Delivered). The
  other 4 have an order line without a SKU.
* **Stock rules from the same table** (Courier Stock Automation > More > SKU conversions >
  Verified SKU table): one manager confirmation approves every ready SKU through the
  normal approval (audit, one counting unit per product). Each SKU converts to units
  of its product's 1-unit pack record (AW-SG-GM-60 = 2 Jar of AW-SG-GM-30). Hosted
  plan (11 Dec 2026): 43 to approve (42 new, plus ARJ-PLS-30 whose old test rule "1"
  is replaced), 4 held (Royal Tobacco: no stock record). Not applied: the button
  writes production rules, so a manager presses it after deployment.
* **Herbal Masala.** Owner confirmed on 10 Dec 2026: 1 Outer = 60 pouches for every
  Herbal Masala, so 60/120/180 packs are 1/2/3 Outers. Its stock is counted in Outers
  on whichever pack record holds it in warehouse 402 (Paan on AW-HM-PN-180 with 1,320,
  Gutka on AW-HM-CR-180 with 540), and all three pack SKUs convert to that record. A
  flavour is held if no record, or more than one, holds its 402 stock (Royal Tobacco
  today: none).

## 17. Everything in Outers, history by day, automatic contents (11 December 2026)

* **Every product is counted in Outers** (owner, 11 Dec 2026). The smallest pack of
  each product is 1 Outer, the next 2, the next 3: Herbal Masala 60/120/180 pouches;
  Brain Fuel "Pack of 1" (AW-BF-CP-30, 60 capsules); Arjuna 30 tablets; Shilajit 30 ml
  (60 ml = 2); gummies 30; Vajrashakti 30/60/90 = 1/2/3. Checked against the store
  (`store.aayushwellness.com`): every "Pack of 1" is the smallest SKU. The store's
  Herbal Masala bulk order "21 OUTERS" (AW-HM-PN/CR/RG-21) is 21 Outers.
  `ims_shopify_delivered.STOCK_OUTERS` is the single source; the Delivered & RTO
  report keeps its own Bottle/Jar labels.
* **Differing rules are replaced** by the verified table (audited, the old rule kept
  in the audit). Hosted, that is only ARJ-PLS-30 (unit "1", a test entry).
* **History by day.** Inventory History > Shipments by day / OFD / RTO Delivered has a
  day picker (any earlier IST day, never a future one) with that day's totals.
  Warehouse 402 stock lists each stock record's balance in Outers with the day's
  courier deductions and RTO additions. Days before activation show expected units
  only: no stock was moved then, and none is moved for them afterwards.
* **Contents from the OMS order.** A parcel no longer waits for staff when its order
  has exactly this one shipment, nothing of the order is on another AWB, the AWB was
  not linked by hand, and every line has a SKU and a quantity: the order lines become
  the parcel contents (audit `ims.shipment_contents_from_order`, no user). Split
  orders, hand-linked AWBs and lines without SKU still need staff. Every other rule is
  unchanged: approved SKU conversion, warehouse 402 only, one deduction per parcel,
  parcels created before activation never deducted.
