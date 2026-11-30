-- Stock Delivered: production data check. COUNTS ONLY, no customer data.
-- To be run by someone with approved production access. Needs psql (it uses
-- psql commands). Use a read-only database login if one exists. From the folder
-- holding this file, fill in the <...> values; -W prompts for the password, so
-- it never appears in the command:
--
--   psql "host=<host> port=5432 dbname=<database> user=<user> sslmode=require" -X -W -f production-counts-readonly.sql -o stock-delivered-counts.txt
--
-- Check that the output shows read_only = on. Section headings print on screen;
-- the result tables are saved to the output file, in the same order.
-- One READ ONLY transaction that always ends in ROLLBACK: nothing can be written.
\set ON_ERROR_STOP on
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '60s';

SELECT current_database() AS database, now() AS checked_at,
       current_setting('transaction_read_only') AS read_only;

\echo '== schema check: columns the Stock Delivered code reads that are MISSING (no rows = none missing)'
WITH required(table_name, column_name) AS (VALUES
  ('orders','order_number'), ('orders','shopify_order_id'), ('orders','customer_id'),
  ('orders','order_datetime'), ('orders','currency'), ('orders','subtotal'),
  ('orders','discount_amount'), ('orders','tax_amount'), ('orders','shipping_charge'),
  ('orders','total_amount'), ('orders','payment_type'), ('orders','payment_status'),
  ('orders','status'), ('orders','fulfillment_status'), ('orders','cancellation_status'),
  ('orders','notes'), ('orders','shopify_tags'), ('orders','shopify_order_note'),
  ('orders','shopify_shipment_status'), ('orders','shipping_address'), ('orders','billing_address'),
  ('orders','shipping_address_sync_status'), ('orders','shipping_address_sync_error'), ('orders','shipping_address_synced_at'),
  ('orders','shipping_address_validation_status'), ('orders','shipping_address_validation_score'), ('orders','shipping_address_validation_reason'),
  ('orders','shipping_address_validated_at'), ('orders','shipping_address_validation_provider_ref'), ('orders','shipping_address_validation_hash'),
  ('orders','confirmed_by_telecaller_id'), ('orders','confirmed_at'), ('orders','shopify_confirmation_fulfillment_id'),
  ('orders','shopify_confirmation_sync_status'), ('orders','shopify_confirmation_sync_error'), ('orders','shopify_confirmation_synced_at'),
  ('orders','id'), ('orders','created_at'), ('orders','updated_at'),
  ('orders','source_system'), ('orders','external_id'), ('orders','external_created_at'),
  ('orders','external_updated_at'), ('orders','last_synced_at'), ('orders','sync_version'),
  ('orders','raw_external_payload'), ('order_items','order_id'), ('order_items','product_variant_id'),
  ('order_items','sku'), ('order_items','product_name'), ('order_items','quantity'),
  ('order_items','unit_price'), ('order_items','discount_amount'), ('order_items','tax_amount'),
  ('order_items','total_amount'), ('order_items','id'), ('order_items','created_at'),
  ('order_items','updated_at'), ('order_items','source_system'), ('order_items','external_id'),
  ('order_items','external_created_at'), ('order_items','external_updated_at'), ('order_items','last_synced_at'),
  ('order_items','sync_version'), ('order_items','raw_external_payload'), ('shipments','order_id'),
  ('shipments','shiprocket_shipment_id'), ('shipments','awb'), ('shipments','courier_id'),
  ('shipments','current_status'), ('shipments','delay_status'), ('shipments','ndr_status'),
  ('shipments','rto_status'), ('shipments','pickup_date'), ('shipments','expected_delivery_date'),
  ('shipments','actual_delivery_date'), ('shipments','current_location'), ('shipments','last_tracking_update_at'),
  ('shipments','shopify_fulfillment_id'), ('shipments','shopify_sync_status'), ('shipments','shopify_sync_error'),
  ('shipments','shopify_synced_at'), ('shipments','id'), ('shipments','created_at'),
  ('shipments','updated_at'), ('shipments','source_system'), ('shipments','external_id'),
  ('shipments','external_created_at'), ('shipments','external_updated_at'), ('shipments','last_synced_at'),
  ('shipments','sync_version'), ('shipments','raw_external_payload'), ('shipment_events','shipment_id'),
  ('shipment_events','external_event_id'), ('shipment_events','status'), ('shipment_events','location'),
  ('shipment_events','event_timestamp'), ('shipment_events','description'), ('shipment_events','courier_name'),
  ('shipment_events','source'), ('shipment_events','raw_payload'), ('shipment_events','created_at'),
  ('shipment_events','id'), ('couriers','name'), ('couriers','code'),
  ('couriers','is_active'), ('couriers','courier_metadata'), ('couriers','id'),
  ('couriers','created_at'), ('couriers','updated_at'), ('couriers','source_system'),
  ('couriers','external_id'), ('couriers','external_created_at'), ('couriers','external_updated_at'),
  ('couriers','last_synced_at'), ('couriers','sync_version'), ('couriers','raw_external_payload'),
  ('product_variants','product_id'), ('product_variants','shopify_variant_id'), ('product_variants','sku'),
  ('product_variants','title'), ('product_variants','title_override'), ('product_variants','price'),
  ('product_variants','compare_at_price'), ('product_variants','inventory_quantity'), ('product_variants','available_quantity'),
  ('product_variants','packets_per_box'), ('product_variants','pack_size'), ('product_variants','weight'),
  ('product_variants','barcode'), ('product_variants','options'), ('product_variants','status'),
  ('product_variants','catalog_variant_id'), ('product_variants','image_url'), ('product_variants','id'),
  ('product_variants','created_at'), ('product_variants','updated_at'), ('product_variants','source_system'),
  ('product_variants','external_id'), ('product_variants','external_created_at'), ('product_variants','external_updated_at'),
  ('product_variants','last_synced_at'), ('product_variants','sync_version'), ('product_variants','raw_external_payload'),
  ('products','shopify_product_id'), ('products','title'), ('products','title_override'),
  ('products','image_url'), ('products','description'), ('products','status'),
  ('products','vendor'), ('products','product_type'), ('products','tags'),
  ('products','id'), ('products','created_at'), ('products','updated_at'),
  ('products','source_system'), ('products','external_id'), ('products','external_created_at'),
  ('products','external_updated_at'), ('products','last_synced_at'), ('products','sync_version'),
  ('products','raw_external_payload'), ('integrations','name'), ('integrations','code'),
  ('integrations','type'), ('integrations','status'), ('integrations','enabled'),
  ('integrations','configuration'), ('integrations','last_sync_at'), ('integrations','last_successful_sync_at'),
  ('integrations','last_failure_at'), ('integrations','last_failure_message'), ('integrations','id'),
  ('integrations','created_at'), ('integrations','updated_at')
)
SELECT r.table_name, r.column_name FROM required r
LEFT JOIN information_schema.columns c
  ON c.table_schema = current_schema() AND c.table_name = r.table_name AND c.column_name = r.column_name
WHERE c.column_name IS NULL ORDER BY 1, 2;

\echo '== database migration version'
SELECT version_num FROM alembic_version;

\echo '== totals'
SELECT (SELECT count(*) FROM orders)                                        AS orders,
       (SELECT count(*) FROM shipments)                                     AS shipments,
       (SELECT count(*) FROM shipments WHERE nullif(btrim(awb), '') IS NOT NULL) AS shipments_with_awb,
       (SELECT count(*) FROM shipment_events)                               AS tracking_events,
       (SELECT count(DISTINCT shipment_id) FROM shipment_events)            AS shipments_with_events,
       (SELECT max(event_timestamp) FROM shipment_events)                   AS latest_tracking_event;

\echo '== shipment status breakdown'
SELECT current_status::text AS status,
       count(*)                              AS shipments,
       count(pickup_date)                    AS with_pickup_date,
       count(actual_delivery_date)           AS with_delivery_date,
       max(updated_at)                       AS last_updated
FROM shipments GROUP BY 1 ORDER BY 1;

\echo '== couriers on shipments'
SELECT coalesce(c.name, '(no courier)') AS courier, count(*) AS shipments
FROM shipments s LEFT JOIN couriers c ON c.id = s.courier_id GROUP BY 1 ORDER BY 2 DESC, 1;

\echo '== date coverage (shipment_created = provider time, else when the row was saved)'
SELECT d.field, count(d.value) AS filled, count(*) - count(d.value) AS missing,
       min(d.value) AS earliest, max(d.value) AS latest
FROM shipments s CROSS JOIN LATERAL (VALUES
  ('1 shipment_created', coalesce(s.external_created_at, s.created_at)),
  ('2 pickup_or_dispatch', s.pickup_date),
  ('3 delivery', s.actual_delivery_date),
  ('4 expected_delivery', s.expected_delivery_date)) AS d(field, value)
GROUP BY 1 ORDER BY 1;

\echo '== orders by number of shipments'
SELECT n AS shipments_per_order, count(*) AS orders
FROM (SELECT order_id, count(*) AS n FROM shipments GROUP BY order_id) x GROUP BY 1 ORDER BY 1;

\echo '== missing tracking information'
WITH s AS (
  SELECT s.*, s.current_status::text AS st,
         EXISTS (SELECT 1 FROM shipment_events e WHERE e.shipment_id = s.id) AS has_events,
         EXISTS (SELECT 1 FROM shipment_events e WHERE e.shipment_id = s.id
                 AND upper(btrim(e.status)) IN ('PICKED UP','SHIPPED')) AS has_pickup_scan
  FROM shipments s)
SELECT g.gap, count(*) FILTER (WHERE g.hit) AS shipments
FROM s CROSS JOIN LATERAL (VALUES
  ('01 no AWB', nullif(btrim(s.awb), '') IS NULL),
  ('02 no courier', s.courier_id IS NULL),
  ('03 no tracking events', NOT s.has_events),
  ('04 past pickup but no tracking events', lower(s.st) NOT IN ('pending','cancelled') AND NOT s.has_events),
  ('05 past pickup but no pickup scan', lower(s.st) NOT IN ('pending','cancelled') AND NOT s.has_pickup_scan),
  ('06 past pickup but no pickup date', lower(s.st) NOT IN ('pending','cancelled') AND s.pickup_date IS NULL),
  ('07 delivered but no delivery date', lower(s.st) = 'delivered' AND s.actual_delivery_date IS NULL),
  ('08 delivered but no tracking events', lower(s.st) = 'delivered' AND NOT s.has_events)) AS g(gap, hit)
GROUP BY 1 ORDER BY 1;

\echo '== freshness of unfinished shipments: age of the newest scan'
SELECT s.current_status::text AS status, count(*) AS shipments,
       count(*) FILTER (WHERE e.last_scan IS NULL)                                   AS never_scanned,
       count(*) FILTER (WHERE e.last_scan > now() - interval '3 days')               AS within_3_days,
       count(*) FILTER (WHERE e.last_scan <= now() - interval '3 days'
                          AND e.last_scan > now() - interval '7 days')               AS days_3_to_7,
       count(*) FILTER (WHERE e.last_scan <= now() - interval '7 days')              AS over_7_days
FROM shipments s LEFT JOIN (
  SELECT shipment_id, max(event_timestamp) AS last_scan FROM shipment_events GROUP BY 1) e
  ON e.shipment_id = s.id
WHERE lower(s.current_status::text) NOT IN ('delivered','cancelled','rto_delivered')
GROUP BY 1 ORDER BY 1;

\echo '== where shipment rows came from, and how fresh they are'
SELECT source_system, count(*) AS shipments, max(created_at) AS newest_created,
       max(updated_at) AS last_updated
FROM shipments GROUP BY 1 ORDER BY 1;

\echo '== which path saved the tracking events (shiprocket_webhook = webhook)'
SELECT source, count(*) AS events, count(*) FILTER (WHERE created_at > now() - interval '24 hours') AS saved_last_24h,
       max(created_at) AS last_saved, max(event_timestamp) AS latest_scan_time
FROM shipment_events GROUP BY 1 ORDER BY 1;

\echo '== Shiprocket webhook deliveries stored, last 30 days'
SELECT w.status::text AS status, count(*) AS deliveries, max(w.received_at) AS last_received
FROM webhook_events w JOIN integrations i ON i.id = w.integration_id
WHERE i.code = 'shiprocket' AND w.received_at > now() - interval '30 days'
GROUP BY 1 ORDER BY 1;

\echo '== Shiprocket sync jobs, last 48 hours (recent rows show jobs are being run)'
SELECT j.entity_type, j.status::text AS status, count(*) AS jobs,
       max(j.created_at) AS last_queued, max(j.completed_at) AS last_completed,
       sum(j.records_created) AS created, sum(j.records_updated) AS updated,
       sum(j.records_failed) AS failed
FROM sync_jobs j JOIN integrations i ON i.id = j.integration_id
WHERE i.code = 'shiprocket' AND j.created_at > now() - interval '48 hours'
GROUP BY 1, 2 ORDER BY 1, 2;

\echo '== Shiprocket integration record'
SELECT status::text AS status, enabled, last_sync_at, last_successful_sync_at, last_failure_at
FROM integrations WHERE code = 'shiprocket';

ROLLBACK;
