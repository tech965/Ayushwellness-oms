# Tracking-only staging: preparation and runbook

Prepared 5 December 2026. **Nothing in this document has been executed** against
Git history, a hosted service or a hosted database. Each step marked
**APPROVAL** needs an explicit go-ahead.

Goal: courier tracking arrives in a separate staging environment and can be
reviewed under IMS → Courier Stock Automation, while no stock of any kind
changes.

## 1. Approvals needed before starting

| # | Decision | Recommendation |
|---|---|---|
| A1 | Commit the current work on `devi-komal` | Yes, after reviewing the file list |
| A2 | Stop tracking the two database backups (section 2) | Yes, as its own commit |
| A3 | Merge `origin/main` into `devi-komal` (section 3) | Yes, after A1 |
| A4 | Push and create a staging deployment | Yes, from a staging branch |
| A5 | How staging gets real courier events (section 6) | Do **not** repoint the production webhook |
| A6 | Whether staging may hold real orders (customer data) | Prefer test orders |
| A7 | Production box inventory: the new default is **off** | Before any production release, decide whether to set it to `true` |
| A8 | Database history cleanup and credential resets (section 2) | Plan with the data owner |

## 2. Sensitive database backups

| File | Tracked | Size | SHA-256 |
|---|---|---|---|
| `apps/api/chat_realdata.db.bak-20260904151151` | Yes, also on `origin/main` | 47,771,648 | `cb29b8eb2d3896a31c8ff2561c90d9c5c62075bfb8669554e967174bce738507` |
| `apps/api/chat_realdata.db.bak-20260909103413-pre-en` | Yes, also on `origin/main` | 47,771,648 | `37cd27f0c03b4cd8c4bc2d3d76cc3d0f050a90b8e82e2d1b0e7227646519ef33` |

They contain customer contact details, order addresses, user password hashes and
refresh tokens. They are reachable from many local and remote branches, added by
commits `e6e2d8c` (2026-09-09) and `3eaa095` (2026-11-28).

`.gitignore` now has `*.db.bak*`. That stops new copies being added; it does
**not** untrack these two.

Related untracked, ignored local copies: `apps/api/chat_realdata.db`,
`apps/api/dev_local_verify.db`.

### Removal from tracking (APPROVAL A2)

1. Copy both files to access-controlled, encrypted storage outside any repository
   and verify the SHA-256 values above.
2. Tell everyone with a clone: pulling the removal **deletes their working copy**
   of these files.
3. `git rm --cached apps/api/chat_realdata.db.bak-20260904151151 apps/api/chat_realdata.db.bak-20260909103413-pre-en`
   (keeps the local files).
4. Confirm `git ls-files "apps/api/chat_realdata*"` prints nothing and the local
   files still have the same SHA-256.
5. Commit that change alone, then carry it to `main` through a pull request.

### Not solved by step 3 (APPROVAL A8)

- The files stay in Git history. A cleanup (`git filter-repo`) rewrites history,
  needs a force push of every affected branch, fresh clones for everyone, and a
  request to GitHub support to purge cached copies and pull request refs.
- Until credentials are changed, treat them as exposed: reset the passwords of
  the users in the backups and invalidate sessions (rotating the production
  `JWT_SECRET` signs everyone out).
- Check who can read the repository, and ask the data owner whether anyone must
  be informed.

## 3. Merging `origin/main` (APPROVAL A3)

State inspected: `HEAD` `7e19932`, `origin/main` `d13548b` (merge base
`475bbf8`; 11 commits: Delhivery, Shopify order recovery, Cashfree
reconciliation). If `origin/main` has moved, repeat the simulation first.

A trial merge in a scratch folder, repeated on 5 December 2026 with all current
files, gave **four conflicted files**. Everything else
merges automatically.

| File | Resolution |
|---|---|
| `apps/api/app/services/shipment_service.py` | Lock all three couriers: `courier = source.startswith(("nimbuspost", "shiprocket", "delhivery"))` and use `courier` in both `if` statements |
| `apps/api/app/services/rto_service.py` | Keep main's `delhivery` check **and** require a recorded dispatch when box automation is off |
| `apps/api/app/workers/celery_app.py` | Keep **both** task module lists and **both** sets of schedule entries |
| `apps/api/tests/test_remittance_migration.py` | Keep the `devi-komal` assertions (single head `f7a2c9e4b1d8`) |

Resolved copies and the simulation scripts are saved in
`%LOCALAPPDATA%\ayush-oms-localdb\backups\staging-start-20261205-144951\merge-resolution`.

`apps/api/alembic/versions/a1f4c7e9b3d8_historical_order_recovery.py` is
untracked here and identical on `main`. Git refuses to merge over an untracked
file, so commit first.

### Order of work

1. Commit the reviewed work (A1). Stage files by name; include every untracked
   source file, or the API will not start. Never stage a database file.
2. Backups removal commit (A2).
3. `git fetch origin`; confirm `origin/main` is still `d13548b`.
4. `git merge origin/main`; resolve the four files as above.
5. Verify: one Alembic head `f7a2c9e4b1d8`; full backend suite; web tests;
   production build; type check **after** the build.
6. Stop if anything fails: `git merge --abort` before the merge commit exists.

## 4. Staging environment

Use a **new** PostgreSQL database and a **new** Redis. A staging worker sharing
production Redis would consume production tasks.

### API and worker (same values on both unless noted)

| Variable | Value |
|---|---|
| `ENVIRONMENT` | `staging` |
| `DEBUG` | `false` |
| `DATABASE_URL` | the new staging database |
| `REDIS_URL` | the new staging Redis |
| `JWT_SECRET` | new random value (API) |
| `CORS_ORIGINS` | the staging web address (API) |
| `SHOPIFY_LIVE_MODE` | `false` (when `true`, tracking is not stored) |
| `COURIER_TRACKING_INGESTION_ENABLED` | `true` |
| `OMS_BOX_INVENTORY_AUTOMATION_ENABLED` | `false` |
| `IMS_SHIPMENT_STOCK_ENABLED` | `false` |
| `IMS_SHIPMENT_STOCK_START_AT` | empty |
| `IMS_SHIPMENT_STOCK_COUNT_AT` | empty |
| `IMS_SHIPMENT_STOCK_COUNT_REFERENCE` | empty |
| `IMS_SHIPMENT_STOCK_TRACKING_MODE_VERIFIED` | `false` |
| `SHIPROCKET_TRACKING_SCHEDULE_ENABLED` | `false` |
| `NIMBUSPOST_SYNC_ENABLED` | `false` |
| `DELHIVERY_SYNC_ENABLED` | `false` |
| `DELHIVERY_WEBHOOK_ENABLED` | `false` |
| `CASHFREE_SYNC_ENABLED` | `false` |
| `SHIPROCKET_WEBHOOK_SECRET` | new, staging-only value (API) |

Leave unset: WhatsApp, Cashfree, Meta and marketplace credentials. Do not copy
production secrets.

Set Shopify or Shiprocket API credentials only if A5/A6 require them:

- With Shiprocket credentials, the worker's scheduled sync calls Shiprocket every
  10 minutes for any seeded integration with an adapter.
- Use a Shopify token with **read-only** scopes: staff actions in the OMS can
  otherwise write tags or fulfilments to the real store.

### Web

`NEXT_PUBLIC_API_URL` = `https://<staging-api>/api/v1`

## 5. Migration and deployment sequence (APPROVAL A4)

1. Create the staging database and Redis. Confirm their addresses are not
   production.
2. From the exact commit being deployed: `alembic upgrade head`. Expected:
   `alembic current` shows `f7a2c9e4b1d8`.
   Chain: `... b6d8f0a2c4e6` → `d2f6b8a1c4e7` and `a1f4c7e9b3d8` →
   `c3a7e9f1b5d2` → `e5b1d7f3a9c4` → `f7a2c9e4b1d8`.
3. `python scripts/seed.py` with `ADMIN_SEED_EMAIL` and a strong
   `ADMIN_SEED_PASSWORD` set (the built-in default is for development only). It
   creates roles, permissions and the integration records.
4. Deploy the API. Check `/health` and the `courier_controls` log line:
   `oms_box_inventory=false`, `warehouse_402_stock_enabled=false`.
5. Deploy the worker from the **same commit**, exactly one instance with beat:
   `celery -A app.workers.celery_app worker -B -Q celery,shiprocket --concurrency=2 --loglevel=info`.
   Within 5 minutes its log must show its own `courier_controls` line with
   `process=worker` and both stock values `false`.
6. Deploy the web app.

Stop if either log line is missing or shows `true` for a stock control.

## 6. Shiprocket webhook (APPROVAL A5)

- Address: `https://<staging-api>/api/v1/webhooks/shipment-updates/tracking`
  (Shiprocket rejects addresses containing "shiprocket").
- Header: `X-Api-Key: <staging SHIPROCKET_WEBHOOK_SECRET>`.
- Events are matched to orders and shipments that already exist in staging.

**Check first whether the Shiprocket account can send to a second address.** If
it holds only one webhook, changing it would cut tracking off from production.

Public sources checked on 5 December 2026 give **no official confirmation of a
second webhook URL or of a test environment**. An old forum reply says only one
URL is supported
([WordPress support thread](https://wordpress.org/support/topic/additional-channel/)),
and Shiprocket's
[API documentation](https://apidocs.shiprocket.in/view/metadata/SzYW1zB2)
describes separate API users and warns that API requests act on live account
data. Confirm in the dashboard (Settings > API > Webhooks) or with Shiprocket
support.

Options, safest first:

1. Replay a few captured payloads, with customer fields removed, against staging.
2. Use a separate Shiprocket test account, if available.
3. Add a second webhook, only if Shiprocket supports it.
4. Real data without touching any webhook: give staging its own Shiprocket API
   user, let it read orders and shipments, and refresh tracking (read calls to
   the real account; needs A5 and A6). `SHIPROCKET_TRACKING_SCHEDULE_ENABLED=true`
   repeats the refresh every 30 minutes; it changes no stock.

### Sanitized replay (no live webhook needed)

`apps/api/scripts/staging_tracking_replay.py` creates three synthetic orders
(`#STG-1001`-`#STG-1003`) and posts 15 invented scans. No customer or
production data is involved, and it refuses production settings, production
addresses and a database that holds other orders.

From `apps/api`, in a shell holding the **staging** variables of section 4:

```bash
python scripts/staging_tracking_replay.py prepare
python scripts/staging_tracking_replay.py snapshot --out stg-before.json
python scripts/staging_tracking_replay.py send --base-url https://<staging-api> --confirm-host <staging-api-host>          # dry run
python scripts/staging_tracking_replay.py send --base-url https://<staging-api> --confirm-host <staging-api-host> --send
python scripts/staging_tracking_replay.py snapshot --compare stg-before.json
```

Expected: the wrong-token probe returns 401; all 15 events return 200; the
Activity tab shows 11 courier events, 2 unmatched AWBs (`STG-AWB-1003B`,
`STG-AWB-9999`) and 1 ignored repeat; the last command prints
`STOCK UNCHANGED`.

A replay proves the staging pipeline. It does not prove Shiprocket's real
payloads or time zone.

## 7. Verification checklist

Record the result of each. Nothing here should change stock.

| # | Check | Expected |
|---|---|---|
| 1 | Courier Stock Automation page | Tracking ON; box inventory OFF; warehouse 402 OFF; no "older version" warning |
| 2 | API and worker `courier_controls` logs | Both stock values `false` |
| 3 | Webhook with a wrong token | HTTP 401 |
| 4 | Webhook for an unknown AWB | HTTP 200; listed under "needing review" |
| 5 | Same webhook again | Counted as an ignored repeat |
| 6 | Run the query below (baseline) | Saved |
| 7 | Events for a test order: pickup, out for delivery, RTO delivered | Visible as courier events |
| 8 | Run the query again | **Identical** to the baseline |
| 9 | Inventory History | No courier rows |
| 10 | Link, Unlink and Dismiss on a test AWB, as a manager and as a read-only user | Behave as labelled; read-only sees no actions |
| 11 | Compare one real scan time with the Shiprocket dashboard | Same instant (confirms the assumed India time) |
| 12 | Stop the worker mid-test, then restart it | Interrupted deliveries are retried and shown |

```sql
SELECT 'ims_ledger' AS t, count(*), coalesce(sum(quantity_delta), 0) FROM ims_ledger
UNION ALL SELECT 'ims_balances', count(*), coalesce(sum(quantity), 0) FROM ims_balances
UNION ALL SELECT 'ims_shipment_movements', count(*), coalesce(sum(quantity), 0) FROM ims_shipment_movements
UNION ALL SELECT 'inventory_movements', count(*), coalesce(sum(quantity_delta), 0) FROM inventory_movements
UNION ALL SELECT 'product_variants', count(*), coalesce(sum(available_quantity), 0) FROM product_variants
UNION ALL SELECT 'order_inventory_reservations', count(*), coalesce(sum(quantity), 0) FROM order_inventory_reservations
UNION ALL SELECT 'rtos', count(*), 0 FROM rtos;
```

**Stop** (disable the webhook, stop the worker) if the query changes, any control
shows ON unexpectedly, or events are attached to the wrong order.

### Local rehearsal (done 5 December 2026)

On the merged code with an empty local database: migrations reached
`e5b1d7f3a9c4`; seed succeeded; all 15 replay events were accepted; the worker
tasks ran; the Activity page, opened in a real browser, showed 11 courier events,
2 unmatched AWBs and 1 repeat with both stock controls OFF; every stock table was
unchanged. This was not a hosted environment and used no Redis.

## 8. Rollback

1. Remove or disable the staging webhook.
2. Stop the staging worker.
3. Redeploy the previous staging build, or delete the staging environment.
4. Do not downgrade migrations to roll back; recreate the staging database
   instead.

## 9. Not covered by staging readiness

Warehouse 402 activation (physical count, SKU conversions, first-shipment check),
the 18 Postgres tests that need database-creation rights, one older failing
Postgres concurrency test, Shiprocket time-zone confirmation, and large-volume
behaviour of the Activity page.
