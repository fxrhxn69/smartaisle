-- Phase 3: shopper app support (white-label config, fulfilment slots, orders).
BEGIN;

-- Public, pre-auth tenant config for white-label apps: only display-safe fields.
CREATE OR REPLACE FUNCTION tenant_public(p_slug text)
RETURNS TABLE (id uuid, slug text, name text, status record_status, currency char(3), default_locale text,
               branding jsonb, ai_enabled boolean, delivery_fee numeric)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public AS $$
  SELECT r.id, r.slug, r.name, r.status, r.currency, r.default_locale, r.branding,
         coalesce((r.settings #>> '{ai,enabled}')::boolean, false),
         coalesce((r.settings #>> '{fulfilment,delivery_fee}')::numeric, 60)
  FROM retailers r WHERE r.slug = lower(p_slug)
$$;
REVOKE ALL ON FUNCTION tenant_public(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tenant_public(text) TO smartaisle_app;

-- Slots are generated on demand; this makes generation idempotent.
CREATE UNIQUE INDEX fulfilment_slots_window_uq ON fulfilment_slots (retailer_id, branch_id, kind, starts_at);
CREATE INDEX order_items_order_idx ON order_items (retailer_id, order_id);
CREATE INDEX order_subs_item_idx ON order_substitutions (retailer_id, order_item_id);

-- Reservations can never exceed stock on hand.
ALTER TABLE inventory ADD CONSTRAINT inventory_reserved_le_on_hand CHECK (qty_reserved <= qty_on_hand);

COMMIT;
