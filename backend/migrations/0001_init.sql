-- =============================================================================
-- SmartAisle — Phase 0 database schema
-- PostgreSQL 16 + pgvector >= 0.7
--
-- Conventions
--   * Every tenant-owned table has `retailer_id uuid NOT NULL`.
--   * Every tenant table exposes UNIQUE (retailer_id, id) so child tables use
--     COMPOSITE foreign keys (retailer_id, x_id) -> parent(retailer_id, id).
--     A row can therefore never point at another tenant's row, even by bug.
--   * Row-Level Security (RLS) is enabled + FORCED on every tenant table and
--     keyed on the session GUC `app.retailer_id` (set per request/transaction
--     by the API: SET LOCAL app.retailer_id = '<uuid>').
--   * The API connects as `smartaisle_app` (no BYPASSRLS). Only migrations and
--     the anonymised benchmark job use `smartaisle_platform` (BYPASSRLS).
--   * Columns suffixed `_enc` hold AES-256-GCM ciphertext (app-level envelope
--     encryption, key from KMS / env). `_hash` columns are HMAC-SHA256 with a
--     server-side pepper, used for equality lookup without decrypting.
--   * Money: numeric(12,2) in the retailer currency (BDT by default).
--
-- Global (non-tenant) tables, deliberately without retailer_id:
--   retailers (the tenant root), allergens (static reference),
--   platform_admins, schema_migrations (owned by the migration tool).
-- =============================================================================

BEGIN;

-- gen_random_uuid() is core since PG13; pgcrypto not required.
CREATE EXTENSION IF NOT EXISTS vector;     -- pgvector
-- pg_trgm is optional: it accelerates ILIKE keyword search but the app works without it.
DO $$ BEGIN
  CREATE EXTENSION IF NOT EXISTS pg_trgm;
EXCEPTION WHEN OTHERS THEN RAISE NOTICE 'pg_trgm unavailable; trigram indexes skipped';
END $$;

-- -----------------------------------------------------------------------------
-- Tenant context
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION current_retailer_id() RETURNS uuid
LANGUAGE sql STABLE AS $$
  SELECT NULLIF(current_setting('app.retailer_id', true), '')::uuid
$$;

CREATE OR REPLACE FUNCTION set_updated_at() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN NEW.updated_at := now(); RETURN NEW; END $$;

-- -----------------------------------------------------------------------------
-- Enums
-- -----------------------------------------------------------------------------
CREATE TYPE staff_role          AS ENUM ('retailer_admin', 'manager', 'staff');
CREATE TYPE record_status       AS ENUM ('active', 'suspended', 'deleted');
CREATE TYPE brand_tier          AS ENUM ('value', 'mainstream', 'premium');
CREATE TYPE unit_measure        AS ENUM ('g', 'kg', 'ml', 'l', 'pcs', 'pack');
CREATE TYPE consent_type        AS ENUM ('personalization', 'marketing');
CREATE TYPE channel             AS ENUM ('app', 'kiosk', 'staff_assist');
CREATE TYPE list_status         AS ENUM ('active', 'ordered', 'archived');
CREATE TYPE item_source         AS ENUM ('ai', 'browse', 'reorder', 'meal_plan', 'staff', 'pantry');
CREATE TYPE fulfilment_type     AS ENUM ('pickup', 'delivery', 'in_store');
CREATE TYPE order_status        AS ENUM ('pending', 'confirmed', 'picking', 'awaiting_substitution',
                                         'ready', 'out_for_delivery', 'completed', 'cancelled');
CREATE TYPE payment_method      AS ENUM ('cash_on_delivery', 'pay_at_counter', 'gateway');
CREATE TYPE payment_status      AS ENUM ('unpaid', 'pending', 'paid', 'failed', 'refunded');
CREATE TYPE substitution_policy AS ENUM ('ask_me', 'no_substitutions');
CREATE TYPE substitution_status AS ENUM ('proposed', 'approved', 'rejected', 'expired');
CREATE TYPE sub_rule_type       AS ENUM ('never_substitute', 'prefer_target', 'block_pair', 'category_policy');
CREATE TYPE task_type           AS ENUM ('pick', 'pack', 'deliver', 'restock', 'verify_age');
CREATE TYPE task_status         AS ENUM ('open', 'in_progress', 'done', 'cancelled');
CREATE TYPE campaign_type       AS ENUM ('discount', 'coupon', 'bundle', 'waste_reduction');
CREATE TYPE campaign_status     AS ENUM ('draft', 'scheduled', 'active', 'paused', 'ended', 'rejected');
CREATE TYPE discount_kind       AS ENUM ('percent', 'fixed');
CREATE TYPE household_role      AS ENUM ('owner', 'editor', 'viewer');
CREATE TYPE unmet_reason        AS ENUM ('no_match', 'out_of_stock', 'restricted', 'over_budget');
CREATE TYPE rec_event           AS ENUM ('impression', 'click', 'add', 'dismiss', 'purchase');
CREATE TYPE ai_override_action  AS ENUM ('disable', 'boost', 'demote');
CREATE TYPE prediction_kind     AS ENUM ('replenishment', 'churn', 'next_purchase');
CREATE TYPE dsr_type            AS ENUM ('export', 'delete');
CREATE TYPE dsr_status          AS ENUM ('requested', 'processing', 'completed', 'failed');
CREATE TYPE review_status       AS ENUM ('pending', 'approved', 'rejected');

-- =============================================================================
-- 1. Tenancy, identity, access
-- =============================================================================
CREATE TABLE retailers (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  slug             text NOT NULL UNIQUE CHECK (slug = lower(slug)),  -- white-label app builds
  name             text   NOT NULL,
  status           record_status NOT NULL DEFAULT 'active',
  currency         char(3) NOT NULL DEFAULT 'BDT',
  timezone         text NOT NULL DEFAULT 'Asia/Dhaka',
  default_locale   text NOT NULL DEFAULT 'bn',
  branding         jsonb NOT NULL DEFAULT '{}',       -- colours, logo URL, app name
  settings         jsonb NOT NULL DEFAULT '{}',       -- kiosk idle secs, OTP limits, AI toggles
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE platform_admins (                       -- SmartAisle operators (not tenants)
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  email            text NOT NULL UNIQUE CHECK (email = lower(email)),
  password_hash    text NOT NULL,                     -- argon2id
  totp_secret_enc  bytea,
  created_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE branches (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  code             text NOT NULL,
  name             text NOT NULL,
  address          text,
  geo_lat          numeric(9,6),
  geo_lng          numeric(9,6),
  opening_hours    jsonb NOT NULL DEFAULT '{}',
  supports         fulfilment_type[] NOT NULL DEFAULT '{pickup,in_store}',
  status           record_status NOT NULL DEFAULT 'active',
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE (retailer_id, id),
  UNIQUE (retailer_id, code)
);

CREATE TABLE staff_users (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  email            text NOT NULL CHECK (email = lower(email)),
  full_name        text NOT NULL,
  password_hash    text NOT NULL,                     -- argon2id
  totp_secret_enc  bytea,                             -- MFA required for retailer_admin
  role             staff_role NOT NULL,
  branch_ids       uuid[] NOT NULL DEFAULT '{}',      -- empty = all branches (admin/manager)
  status           record_status NOT NULL DEFAULT 'active',
  failed_logins    int NOT NULL DEFAULT 0,
  locked_until     timestamptz,
  last_login_at    timestamptz,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE (retailer_id, id),
  UNIQUE (retailer_id, email)
);

CREATE TABLE shoppers (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  phone_hash       bytea NOT NULL,                    -- HMAC(E.164 phone); lookup key
  phone_enc        bytea NOT NULL,                    -- encrypted E.164 phone
  phone_last4      char(4) NOT NULL,                  -- for masked display "+880 •••• 1234"
  name_enc         bytea,
  preferred_locale text NOT NULL DEFAULT 'bn',
  age_verified_at  timestamptz,                       -- set by staff after ID check
  age_verified_by  uuid,
  accessibility    jsonb NOT NULL DEFAULT '{}',       -- large_text, voice
  status           record_status NOT NULL DEFAULT 'active',
  deleted_at       timestamptz,                       -- soft delete, then purge job
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE (retailer_id, id),
  UNIQUE (retailer_id, phone_hash),
  FOREIGN KEY (retailer_id, age_verified_by) REFERENCES staff_users (retailer_id, id)
);

CREATE TABLE shopper_devices (                       -- device binding
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  shopper_id       uuid NOT NULL,
  device_id_hash   bytea NOT NULL,
  platform         text NOT NULL,                     -- android | ios | web
  push_token_enc   bytea,
  bound_at         timestamptz NOT NULL DEFAULT now(),
  last_seen_at     timestamptz,
  revoked_at       timestamptz,
  UNIQUE (retailer_id, id),
  UNIQUE (retailer_id, shopper_id, device_id_hash),
  FOREIGN KEY (retailer_id, shopper_id) REFERENCES shoppers (retailer_id, id) ON DELETE CASCADE
);

CREATE TABLE otp_challenges (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  phone_hash       bytea NOT NULL,
  code_hash        bytea NOT NULL,                    -- HMAC(code + challenge id); never plaintext
  device_id_hash   bytea NOT NULL,                    -- verify must come from same device
  ip_hash          bytea,
  attempts         smallint NOT NULL DEFAULT 0,       -- max 5, then challenge is dead
  expires_at       timestamptz NOT NULL,              -- +5 min
  consumed_at      timestamptz,
  created_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX otp_lookup_idx ON otp_challenges (retailer_id, phone_hash, created_at DESC);

CREATE TABLE refresh_tokens (                        -- rotation + reuse detection by family
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  subject_type     text NOT NULL CHECK (subject_type IN ('shopper','staff','kiosk')),
  subject_id       uuid NOT NULL,
  family_id        uuid NOT NULL,
  token_hash       bytea NOT NULL UNIQUE,
  device_id_hash   bytea,
  expires_at       timestamptz NOT NULL,
  revoked_at       timestamptz,
  replaced_by      uuid,
  created_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX refresh_family_idx ON refresh_tokens (retailer_id, family_id);

CREATE TABLE consents (                              -- append-only history; latest row wins
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  shopper_id       uuid NOT NULL,
  consent          consent_type NOT NULL,
  granted          boolean NOT NULL,
  policy_version   text NOT NULL,
  source           channel NOT NULL,
  created_at       timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (retailer_id, shopper_id) REFERENCES shoppers (retailer_id, id) ON DELETE CASCADE
);
CREATE INDEX consents_latest_idx ON consents (retailer_id, shopper_id, consent, created_at DESC);

CREATE TABLE kiosk_devices (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  branch_id        uuid NOT NULL,
  name             text NOT NULL,
  device_key_hash  bytea NOT NULL,                    -- provisioning secret (rotatable)
  status           record_status NOT NULL DEFAULT 'active',
  last_heartbeat   timestamptz,
  created_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE (retailer_id, id),
  FOREIGN KEY (retailer_id, branch_id) REFERENCES branches (retailer_id, id)
);

-- =============================================================================
-- 2. Households, profiles, pantry, loyalty
-- =============================================================================
CREATE TABLE allergens (                             -- global reference (EU-14 + regional)
  code             text PRIMARY KEY,                  -- 'peanut','tree_nut','milk','egg','gluten',...
  name_en          text NOT NULL,
  name_bn          text NOT NULL
);

CREATE TABLE households (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  name             text NOT NULL DEFAULT 'Home',
  owner_shopper_id uuid NOT NULL,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE (retailer_id, id),
  FOREIGN KEY (retailer_id, owner_shopper_id) REFERENCES shoppers (retailer_id, id)
);

CREATE TABLE household_members (
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  household_id     uuid NOT NULL,
  shopper_id       uuid NOT NULL,
  role             household_role NOT NULL DEFAULT 'editor',
  joined_at        timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (retailer_id, household_id, shopper_id),
  FOREIGN KEY (retailer_id, household_id) REFERENCES households (retailer_id, id) ON DELETE CASCADE,
  FOREIGN KEY (retailer_id, shopper_id)   REFERENCES shoppers  (retailer_id, id) ON DELETE CASCADE
);

CREATE TABLE household_profiles (                    -- 1:1 with household; safety-critical
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  household_id     uuid NOT NULL,
  adults           smallint NOT NULL DEFAULT 1 CHECK (adults BETWEEN 0 AND 30),
  children         smallint NOT NULL DEFAULT 0 CHECK (children BETWEEN 0 AND 30),
  child_ages       smallint[] NOT NULL DEFAULT '{}',
  allergens        text[] NOT NULL DEFAULT '{}',      -- codes from allergens; HARD filter
  diet_tags        text[] NOT NULL DEFAULT '{}',      -- halal, vegetarian, vegan, diabetic_friendly...
  avoid_terms      text[] NOT NULL DEFAULT '{}',      -- free-form exclusions ("pork", "msg")
  weekly_budget    numeric(12,2),
  brand_prefs      jsonb NOT NULL DEFAULT '{}',       -- {"prefer":[brand_id], "avoid":[brand_id]}
  updated_by       uuid,
  updated_at       timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (retailer_id, household_id),
  FOREIGN KEY (retailer_id, household_id) REFERENCES households (retailer_id, id) ON DELETE CASCADE
);

CREATE TABLE loyalty_accounts (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  shopper_id       uuid NOT NULL,
  points_balance   int NOT NULL DEFAULT 0 CHECK (points_balance >= 0),
  tier             text NOT NULL DEFAULT 'basic',
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE (retailer_id, id),
  UNIQUE (retailer_id, shopper_id),
  FOREIGN KEY (retailer_id, shopper_id) REFERENCES shoppers (retailer_id, id) ON DELETE CASCADE
);

-- =============================================================================
-- 3. Catalogue
-- =============================================================================
CREATE TABLE categories (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  parent_id        uuid,
  slug             text NOT NULL,
  path             text NOT NULL,                     -- 'grocery/dairy/milk' (materialised)
  name_en          text NOT NULL,
  name_bn          text,
  department       text NOT NULL,                     -- grocery|household|personal_care|electronics|...
  UNIQUE (retailer_id, id),
  UNIQUE (retailer_id, path),
  FOREIGN KEY (retailer_id, parent_id) REFERENCES categories (retailer_id, id)
);

CREATE TABLE brands (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  name             text NOT NULL,
  tier             brand_tier NOT NULL DEFAULT 'mainstream',
  is_private_label boolean NOT NULL DEFAULT false,
  UNIQUE (retailer_id, id),
  UNIQUE (retailer_id, name)
);

CREATE TABLE products (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  sku              text NOT NULL,
  barcode          text,
  name_en          text NOT NULL,
  name_bn          text,
  description      text,                              -- UNTRUSTED text: never treated as instructions
  category_id      uuid NOT NULL,
  brand_id         uuid,
  unit_size        numeric(12,3) NOT NULL,            -- e.g. 500
  unit             unit_measure NOT NULL,             -- e.g. g
  attributes       jsonb NOT NULL DEFAULT '{}',       -- {"wattage":800,"material":"steel"}
  nutrition        jsonb,                             -- per 100g/ml: kcal, protein_g, sugar_g, sodium_mg...
  allergens        text[] NOT NULL DEFAULT '{}',      -- contains
  may_contain      text[] NOT NULL DEFAULT '{}',      -- trace warnings (also excluded for allergic households)
  allergen_info_verified boolean NOT NULL DEFAULT false, -- false => treated as UNKNOWN for allergic households
  diet_tags        text[] NOT NULL DEFAULT '{}',
  use_cases        text[] NOT NULL DEFAULT '{}',      -- 'leaking tap','gift kids 8-12'
  shelf_life_days  int,
  min_age          smallint,                          -- age-restricted (e.g. 18 for tobacco/energy drinks)
  ai_suggestible   boolean NOT NULL DEFAULT true,     -- retailer kill-switch per product
  is_active        boolean NOT NULL DEFAULT true,
  search_tsv       tsvector,                          -- maintained by trigger
  embedding        vector(384),                       -- multilingual-e5-small (see assumptions)
  embedding_model  text,
  embedded_at      timestamptz,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE (retailer_id, id),
  UNIQUE (retailer_id, sku),
  FOREIGN KEY (retailer_id, category_id) REFERENCES categories (retailer_id, id),
  FOREIGN KEY (retailer_id, brand_id)    REFERENCES brands (retailer_id, id)
);
CREATE INDEX products_tsv_idx      ON products USING gin (search_tsv);
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm') THEN
    CREATE INDEX products_trgm_idx    ON products USING gin (name_en gin_trgm_ops);
    CREATE INDEX products_trgm_bn_idx ON products USING gin (name_bn gin_trgm_ops);
  END IF;
END $$;
CREATE INDEX products_allergen_idx ON products USING gin (allergens);
CREATE INDEX products_cat_idx      ON products (retailer_id, category_id) WHERE is_active;
CREATE INDEX products_embed_idx    ON products USING hnsw (embedding vector_cosine_ops);

CREATE OR REPLACE FUNCTION products_tsv_refresh() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  NEW.search_tsv :=
      setweight(to_tsvector('simple', coalesce(NEW.name_en,'') || ' ' || coalesce(NEW.name_bn,'')), 'A')
   || setweight(to_tsvector('simple', array_to_string(NEW.use_cases || NEW.diet_tags, ' ')), 'B')
   || setweight(to_tsvector('simple', coalesce(NEW.description,'')), 'C');
  RETURN NEW;
END $$;
CREATE TRIGGER products_tsv BEFORE INSERT OR UPDATE ON products
  FOR EACH ROW EXECUTE FUNCTION products_tsv_refresh();

CREATE TABLE product_prices (                        -- per-branch price; cost is retailer-only
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  product_id       uuid NOT NULL,
  branch_id        uuid NOT NULL,
  list_price       numeric(12,2) NOT NULL CHECK (list_price >= 0),
  cost_price       numeric(12,2) NOT NULL CHECK (cost_price >= 0),  -- never exposed to shoppers/LLM
  valid_from       timestamptz NOT NULL DEFAULT now(),
  valid_to         timestamptz,
  UNIQUE (retailer_id, id),
  FOREIGN KEY (retailer_id, product_id) REFERENCES products (retailer_id, id),
  FOREIGN KEY (retailer_id, branch_id)  REFERENCES branches (retailer_id, id)
);
CREATE INDEX prices_current_idx ON product_prices (retailer_id, branch_id, product_id, valid_from DESC);

CREATE TABLE product_enrichment_suggestions (        -- AI catalogue enrichment, human-reviewed
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  product_id       uuid NOT NULL,
  source           text NOT NULL,                     -- 'llm_text' | 'llm_image'
  suggested        jsonb NOT NULL,                    -- {category_path, attributes, use_cases, diet_tags, allergens}
  status           review_status NOT NULL DEFAULT 'pending',
  reviewed_by      uuid,
  reviewed_at      timestamptz,
  created_at       timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (retailer_id, product_id)  REFERENCES products (retailer_id, id) ON DELETE CASCADE,
  FOREIGN KEY (retailer_id, reviewed_by) REFERENCES staff_users (retailer_id, id)
);

-- =============================================================================
-- 4. Inventory & POS sync
-- =============================================================================
CREATE TABLE inventory (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  branch_id        uuid NOT NULL,
  product_id       uuid NOT NULL,
  qty_on_hand      numeric(12,3) NOT NULL DEFAULT 0,
  qty_reserved     numeric(12,3) NOT NULL DEFAULT 0,  -- held by open orders
  low_stock_at     numeric(12,3) NOT NULL DEFAULT 5,  -- in/low/out threshold
  reorder_point    numeric(12,3),
  aisle            text,
  shelf            text,
  next_restock_at  date,
  synced_at        timestamptz,                       -- last POS/ERP sync
  updated_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE (retailer_id, id),
  UNIQUE (retailer_id, branch_id, product_id),
  FOREIGN KEY (retailer_id, branch_id)  REFERENCES branches (retailer_id, id),
  FOREIGN KEY (retailer_id, product_id) REFERENCES products (retailer_id, id)
);
CREATE INDEX inventory_product_idx ON inventory (retailer_id, product_id);

CREATE TABLE inventory_batches (                     -- expiry tracking for waste-reduction
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  branch_id        uuid NOT NULL,
  product_id       uuid NOT NULL,
  batch_code       text,
  qty              numeric(12,3) NOT NULL,
  expires_on       date,
  received_at      timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (retailer_id, branch_id)  REFERENCES branches (retailer_id, id),
  FOREIGN KEY (retailer_id, product_id) REFERENCES products (retailer_id, id)
);
CREATE INDEX batches_expiry_idx ON inventory_batches (retailer_id, branch_id, expires_on) WHERE qty > 0;

CREATE TABLE stock_movements (
  id               bigserial PRIMARY KEY,
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  branch_id        uuid NOT NULL,
  product_id       uuid NOT NULL,
  delta            numeric(12,3) NOT NULL,
  reason           text NOT NULL,                     -- sale|restock|adjust|reserve|release|waste
  ref_type         text,
  ref_id           uuid,
  created_at       timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (retailer_id, branch_id)  REFERENCES branches (retailer_id, id),
  FOREIGN KEY (retailer_id, product_id) REFERENCES products (retailer_id, id)
);

CREATE TABLE pos_sync_runs (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  adapter          text NOT NULL,                     -- 'mock_csv' | 'mock_rest' | vendor
  kind             text NOT NULL,                     -- products|prices|inventory|sales
  status           text NOT NULL,                     -- running|succeeded|failed|partial
  stats            jsonb NOT NULL DEFAULT '{}',
  error            text,
  started_at       timestamptz NOT NULL DEFAULT now(),
  finished_at      timestamptz
);

CREATE TABLE sales_transactions (                    -- POS history (forecasting + CF)
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  branch_id        uuid NOT NULL,
  shopper_id       uuid,                              -- null for anonymous walk-ins
  external_ref     text,
  sold_at          timestamptz NOT NULL,
  total            numeric(12,2) NOT NULL,
  UNIQUE (retailer_id, id),
  FOREIGN KEY (retailer_id, branch_id)  REFERENCES branches (retailer_id, id),
  FOREIGN KEY (retailer_id, shopper_id) REFERENCES shoppers (retailer_id, id) ON DELETE SET NULL (shopper_id)
);
CREATE INDEX sales_time_idx ON sales_transactions (retailer_id, branch_id, sold_at);

CREATE TABLE sales_lines (
  id               bigserial PRIMARY KEY,
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  transaction_id   uuid NOT NULL,
  product_id       uuid NOT NULL,
  qty              numeric(12,3) NOT NULL,
  unit_price       numeric(12,2) NOT NULL,
  discount         numeric(12,2) NOT NULL DEFAULT 0,
  FOREIGN KEY (retailer_id, transaction_id) REFERENCES sales_transactions (retailer_id, id) ON DELETE CASCADE,
  FOREIGN KEY (retailer_id, product_id)     REFERENCES products (retailer_id, id)
);
CREATE INDEX sales_lines_product_idx ON sales_lines (retailer_id, product_id);

-- =============================================================================
-- 5. Lists, orders, fulfilment, payments
-- =============================================================================
CREATE TABLE shopping_lists (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  owner_shopper_id uuid,                              -- null while on an anonymous kiosk session
  household_id     uuid,                              -- set => shared, members can edit
  branch_id        uuid NOT NULL,
  name             text NOT NULL DEFAULT 'My list',
  status           list_status NOT NULL DEFAULT 'active',
  budget_cap       numeric(12,2),
  version          int NOT NULL DEFAULT 1,            -- optimistic concurrency for family editing
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE (retailer_id, id),
  FOREIGN KEY (retailer_id, owner_shopper_id) REFERENCES shoppers (retailer_id, id) ON DELETE CASCADE,
  FOREIGN KEY (retailer_id, household_id)     REFERENCES households (retailer_id, id) ON DELETE SET NULL (household_id),
  FOREIGN KEY (retailer_id, branch_id)        REFERENCES branches (retailer_id, id)
);

CREATE TABLE shopping_list_items (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  list_id          uuid NOT NULL,
  product_id       uuid NOT NULL,
  qty              numeric(12,3) NOT NULL CHECK (qty > 0),
  source           item_source NOT NULL,
  reason           text,                              -- "why this?" shown to shopper
  is_promoted      boolean NOT NULL DEFAULT false,    -- disclosed in UI
  ai_session_id    uuid,
  added_by         uuid,                              -- shopper id (family sharing)
  checked          boolean NOT NULL DEFAULT false,
  created_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE (retailer_id, id),
  UNIQUE (retailer_id, list_id, product_id),
  FOREIGN KEY (retailer_id, list_id)    REFERENCES shopping_lists (retailer_id, id) ON DELETE CASCADE,
  FOREIGN KEY (retailer_id, product_id) REFERENCES products (retailer_id, id)
);

CREATE TABLE fulfilment_slots (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  branch_id        uuid NOT NULL,
  kind             fulfilment_type NOT NULL CHECK (kind IN ('pickup','delivery')),
  starts_at        timestamptz NOT NULL,
  ends_at          timestamptz NOT NULL,
  capacity         int NOT NULL CHECK (capacity >= 0),   -- derived from staff capacity
  booked           int NOT NULL DEFAULT 0,
  CHECK (booked <= capacity),
  UNIQUE (retailer_id, id),
  FOREIGN KEY (retailer_id, branch_id) REFERENCES branches (retailer_id, id)
);

CREATE TABLE orders (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  order_no         text NOT NULL,                     -- human-friendly, per retailer
  shopper_id       uuid NOT NULL,
  branch_id        uuid NOT NULL,
  list_id          uuid,
  fulfilment       fulfilment_type NOT NULL,
  slot_id          uuid,
  status           order_status NOT NULL DEFAULT 'pending',
  sub_policy       substitution_policy NOT NULL DEFAULT 'ask_me',
  subtotal         numeric(12,2) NOT NULL,
  discount_total   numeric(12,2) NOT NULL DEFAULT 0,
  delivery_fee     numeric(12,2) NOT NULL DEFAULT 0,
  total            numeric(12,2) NOT NULL,
  payment_method   payment_method NOT NULL,
  payment_status   payment_status NOT NULL DEFAULT 'unpaid',
  delivery_address_enc bytea,
  requires_age_check boolean NOT NULL DEFAULT false,
  placed_via       channel NOT NULL,
  points_earned    int NOT NULL DEFAULT 0,
  idempotency_key  text NOT NULL,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE (retailer_id, id),
  UNIQUE (retailer_id, order_no),
  UNIQUE (retailer_id, shopper_id, idempotency_key),
  FOREIGN KEY (retailer_id, shopper_id) REFERENCES shoppers (retailer_id, id),
  FOREIGN KEY (retailer_id, branch_id)  REFERENCES branches (retailer_id, id),
  FOREIGN KEY (retailer_id, list_id)    REFERENCES shopping_lists (retailer_id, id) ON DELETE SET NULL (list_id),
  FOREIGN KEY (retailer_id, slot_id)    REFERENCES fulfilment_slots (retailer_id, id)
);
CREATE INDEX orders_branch_status_idx ON orders (retailer_id, branch_id, status, created_at DESC);
CREATE INDEX orders_shopper_idx       ON orders (retailer_id, shopper_id, created_at DESC);

CREATE TABLE order_items (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  order_id         uuid NOT NULL,
  product_id       uuid NOT NULL,
  qty              numeric(12,3) NOT NULL CHECK (qty > 0),
  unit_price       numeric(12,2) NOT NULL,            -- price snapshot at order time
  line_total       numeric(12,2) NOT NULL,
  picked_qty       numeric(12,3),
  status           text NOT NULL DEFAULT 'pending',   -- pending|picked|substituted|unavailable
  UNIQUE (retailer_id, id),
  FOREIGN KEY (retailer_id, order_id)   REFERENCES orders (retailer_id, id) ON DELETE CASCADE,
  FOREIGN KEY (retailer_id, product_id) REFERENCES products (retailer_id, id)
);

CREATE TABLE order_substitutions (                   -- every swap needs shopper approval
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  order_item_id    uuid NOT NULL,
  proposed_product_id uuid NOT NULL,
  proposed_qty     numeric(12,3) NOT NULL,
  price_diff       numeric(12,2) NOT NULL,
  reason           text NOT NULL,
  status           substitution_status NOT NULL DEFAULT 'proposed',
  proposed_by      uuid,                              -- staff user
  expires_at       timestamptz NOT NULL,
  decided_at       timestamptz,
  created_at       timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (retailer_id, order_item_id)       REFERENCES order_items (retailer_id, id) ON DELETE CASCADE,
  FOREIGN KEY (retailer_id, proposed_product_id) REFERENCES products (retailer_id, id),
  FOREIGN KEY (retailer_id, proposed_by)         REFERENCES staff_users (retailer_id, id)
);

CREATE TABLE payments (                              -- NO card data, ever: gateway tokens/refs only
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  order_id         uuid NOT NULL,
  gateway          text NOT NULL,                     -- 'cod' | 'mock' | vendor
  gateway_ref      text,
  amount           numeric(12,2) NOT NULL,
  status           payment_status NOT NULL,
  metadata         jsonb NOT NULL DEFAULT '{}',       -- redacted gateway response
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE (gateway, gateway_ref),
  FOREIGN KEY (retailer_id, order_id) REFERENCES orders (retailer_id, id)
);

CREATE TABLE staff_tasks (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  branch_id        uuid NOT NULL,
  order_id         uuid,
  type             task_type NOT NULL,
  assignee_id      uuid,
  status           task_status NOT NULL DEFAULT 'open',
  due_at           timestamptz,
  notes            text,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (retailer_id, branch_id)   REFERENCES branches (retailer_id, id),
  FOREIGN KEY (retailer_id, order_id)    REFERENCES orders (retailer_id, id) ON DELETE CASCADE,
  FOREIGN KEY (retailer_id, assignee_id) REFERENCES staff_users (retailer_id, id)
);

CREATE TABLE loyalty_ledger (
  id               bigserial PRIMARY KEY,
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  account_id       uuid NOT NULL,
  delta            int NOT NULL,
  reason           text NOT NULL,                     -- earn_order|redeem|adjust|expire
  order_id         uuid,
  created_at       timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (retailer_id, account_id) REFERENCES loyalty_accounts (retailer_id, id) ON DELETE CASCADE,
  FOREIGN KEY (retailer_id, order_id)   REFERENCES orders (retailer_id, id)
);

-- =============================================================================
-- 6. Retailer controls: substitution rules, campaigns, AI overrides
-- =============================================================================
CREATE TABLE substitution_rules (                    -- override the AI substitution engine
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  rule_type        sub_rule_type NOT NULL,
  source_product_id  uuid,
  source_category_id uuid,
  target_product_id  uuid,
  params           jsonb NOT NULL DEFAULT '{}',       -- e.g. {"max_price_increase_pct":10,"same_brand_tier":true}
  priority         int NOT NULL DEFAULT 100,
  active           boolean NOT NULL DEFAULT true,
  created_by       uuid NOT NULL,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  CHECK (source_product_id IS NOT NULL OR source_category_id IS NOT NULL),
  FOREIGN KEY (retailer_id, source_product_id)  REFERENCES products (retailer_id, id) ON DELETE CASCADE,
  FOREIGN KEY (retailer_id, source_category_id) REFERENCES categories (retailer_id, id) ON DELETE CASCADE,
  FOREIGN KEY (retailer_id, target_product_id)  REFERENCES products (retailer_id, id) ON DELETE CASCADE,
  FOREIGN KEY (retailer_id, created_by)         REFERENCES staff_users (retailer_id, id)
);

CREATE TABLE customer_segments (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  name             text NOT NULL,
  definition       jsonb NOT NULL,                    -- rule DSL or model cluster id
  is_auto          boolean NOT NULL DEFAULT false,
  member_count     int NOT NULL DEFAULT 0,
  refreshed_at     timestamptz,
  UNIQUE (retailer_id, id)
);

CREATE TABLE segment_memberships (                   -- only for shoppers with personalization consent
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  segment_id       uuid NOT NULL,
  shopper_id       uuid NOT NULL,
  PRIMARY KEY (retailer_id, segment_id, shopper_id),
  FOREIGN KEY (retailer_id, segment_id) REFERENCES customer_segments (retailer_id, id) ON DELETE CASCADE,
  FOREIGN KEY (retailer_id, shopper_id) REFERENCES shoppers (retailer_id, id) ON DELETE CASCADE
);

CREATE TABLE campaigns (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  name             text NOT NULL,
  type             campaign_type NOT NULL,
  status           campaign_status NOT NULL DEFAULT 'draft',
  discount_kind    discount_kind NOT NULL,
  discount_value   numeric(12,2) NOT NULL CHECK (discount_value > 0),
  min_margin_pct   numeric(5,2) NOT NULL,             -- guardrail: (price_after - cost)/price_after >= this
  is_sponsored     boolean NOT NULL DEFAULT false,    -- brand-funded => "Promoted" label
  segment_id       uuid,
  branch_ids       uuid[] NOT NULL DEFAULT '{}',      -- empty = all
  budget           numeric(12,2),
  starts_at        timestamptz NOT NULL,
  ends_at          timestamptz NOT NULL,
  created_by       uuid NOT NULL,
  approved_by      uuid,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  CHECK (ends_at > starts_at),
  UNIQUE (retailer_id, id),
  FOREIGN KEY (retailer_id, segment_id)  REFERENCES customer_segments (retailer_id, id),
  FOREIGN KEY (retailer_id, created_by)  REFERENCES staff_users (retailer_id, id),
  FOREIGN KEY (retailer_id, approved_by) REFERENCES staff_users (retailer_id, id)
);

CREATE TABLE campaign_products (
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  campaign_id      uuid NOT NULL,
  product_id       uuid NOT NULL,
  PRIMARY KEY (retailer_id, campaign_id, product_id),
  FOREIGN KEY (retailer_id, campaign_id) REFERENCES campaigns (retailer_id, id) ON DELETE CASCADE,
  FOREIGN KEY (retailer_id, product_id)  REFERENCES products (retailer_id, id)
);

CREATE TABLE coupons (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  campaign_id      uuid NOT NULL,
  shopper_id       uuid,                              -- personalised coupon (requires marketing consent)
  code             text NOT NULL,
  expires_at       timestamptz NOT NULL,
  redeemed_at      timestamptz,
  order_id         uuid,
  UNIQUE (retailer_id, code),
  FOREIGN KEY (retailer_id, campaign_id) REFERENCES campaigns (retailer_id, id) ON DELETE CASCADE,
  FOREIGN KEY (retailer_id, shopper_id)  REFERENCES shoppers (retailer_id, id) ON DELETE CASCADE,
  FOREIGN KEY (retailer_id, order_id)    REFERENCES orders (retailer_id, id)
);

CREATE TABLE ai_overrides (                          -- retailer can disable/boost any AI suggestion
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  product_id       uuid,
  category_id      uuid,
  action           ai_override_action NOT NULL,
  weight           numeric(4,2) NOT NULL DEFAULT 1.0,
  reason           text,
  active           boolean NOT NULL DEFAULT true,
  created_by       uuid NOT NULL,
  created_at       timestamptz NOT NULL DEFAULT now(),
  CHECK (product_id IS NOT NULL OR category_id IS NOT NULL),
  FOREIGN KEY (retailer_id, product_id)  REFERENCES products (retailer_id, id) ON DELETE CASCADE,
  FOREIGN KEY (retailer_id, category_id) REFERENCES categories (retailer_id, id) ON DELETE CASCADE,
  FOREIGN KEY (retailer_id, created_by)  REFERENCES staff_users (retailer_id, id)
);

-- =============================================================================
-- 7. AI assistant, audit of tool calls, unmet demand, recommendations
-- =============================================================================
CREATE TABLE ai_sessions (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  shopper_id       uuid,                              -- null for anonymous kiosk session
  staff_user_id    uuid,                              -- staff assist mode
  kiosk_id         uuid,
  branch_id        uuid NOT NULL,
  household_id     uuid,
  channel          channel NOT NULL,
  locale           text NOT NULL DEFAULT 'bn',
  mode             text NOT NULL DEFAULT 'smart_list', -- smart_list|budget|meal_plan
  requirement      jsonb,                             -- structured output of requirement builder
  followups_asked  smallint NOT NULL DEFAULT 0,       -- hard cap 4
  model            text NOT NULL,
  input_tokens     int NOT NULL DEFAULT 0,
  output_tokens    int NOT NULL DEFAULT 0,
  status           text NOT NULL DEFAULT 'open',      -- open|completed|abandoned|expired
  created_at       timestamptz NOT NULL DEFAULT now(),
  ended_at         timestamptz,
  UNIQUE (retailer_id, id),
  FOREIGN KEY (retailer_id, shopper_id)    REFERENCES shoppers (retailer_id, id) ON DELETE SET NULL (shopper_id),
  FOREIGN KEY (retailer_id, staff_user_id) REFERENCES staff_users (retailer_id, id),
  FOREIGN KEY (retailer_id, kiosk_id)      REFERENCES kiosk_devices (retailer_id, id),
  FOREIGN KEY (retailer_id, branch_id)     REFERENCES branches (retailer_id, id),
  FOREIGN KEY (retailer_id, household_id)  REFERENCES households (retailer_id, id) ON DELETE SET NULL (household_id)
);

CREATE TABLE ai_messages (                           -- PII-redacted transcript; 90-day retention
  id               bigserial PRIMARY KEY,
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  session_id       uuid NOT NULL,
  role             text NOT NULL,                     -- user|assistant
  content          jsonb NOT NULL,                    -- Anthropic content blocks, redacted
  created_at       timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (retailer_id, session_id) REFERENCES ai_sessions (retailer_id, id) ON DELETE CASCADE
);

CREATE TABLE ai_tool_calls (                         -- audit log of EVERY tool invocation
  id               bigserial PRIMARY KEY,
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  session_id       uuid NOT NULL,
  tool_use_id      text NOT NULL,
  tool_name        text NOT NULL,
  input            jsonb NOT NULL,                    -- redacted (phones/emails/addresses stripped)
  result_summary   jsonb NOT NULL,                    -- counts + product ids, not full payload
  product_ids      uuid[] NOT NULL DEFAULT '{}',      -- grounding set for later validation
  status           text NOT NULL,                     -- ok|empty|rejected|error
  latency_ms       int,
  created_at       timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (retailer_id, session_id) REFERENCES ai_sessions (retailer_id, id) ON DELETE CASCADE
);
CREATE INDEX ai_tool_calls_session_idx ON ai_tool_calls (retailer_id, session_id);

CREATE TABLE unmet_demand (                          -- aggregated; one row per normalised need
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  branch_id        uuid NOT NULL,
  normalized_need  text NOT NULL,                     -- lowercased, PII-scrubbed
  category_guess   text,
  reason           unmet_reason NOT NULL,
  request_count    int NOT NULL DEFAULT 1,
  sample_queries   text[] NOT NULL DEFAULT '{}',      -- max 5, scrubbed
  first_seen_at    timestamptz NOT NULL DEFAULT now(),
  last_seen_at     timestamptz NOT NULL DEFAULT now(),
  UNIQUE (retailer_id, branch_id, normalized_need, reason),
  FOREIGN KEY (retailer_id, branch_id) REFERENCES branches (retailer_id, id)
);

CREATE TABLE recommendation_events (
  id               bigserial PRIMARY KEY,
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  shopper_id       uuid,
  product_id       uuid NOT NULL,
  event            rec_event NOT NULL,
  surface          text NOT NULL,                     -- home|assistant|cross_sell|substitute|offer
  rank             smallint,
  is_promoted      boolean NOT NULL DEFAULT false,
  model_version    text,
  context          jsonb NOT NULL DEFAULT '{}',       -- time bucket, season, festival
  created_at       timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (retailer_id, shopper_id) REFERENCES shoppers (retailer_id, id) ON DELETE SET NULL (shopper_id),
  FOREIGN KEY (retailer_id, product_id) REFERENCES products (retailer_id, id)
);
CREATE INDEX rec_events_shopper_idx ON recommendation_events (retailer_id, shopper_id, created_at DESC);

-- =============================================================================
-- 8. Quantity estimation, pantry, recipes / meal plans
-- =============================================================================
CREATE TABLE consumption_rates (                     -- default per-person rates (seeded per retailer)
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  category_id      uuid NOT NULL,
  unit             unit_measure NOT NULL,
  per_adult_day    numeric(10,3) NOT NULL,
  per_child_day    numeric(10,3) NOT NULL,
  notes            text,
  UNIQUE (retailer_id, category_id),
  FOREIGN KEY (retailer_id, category_id) REFERENCES categories (retailer_id, id) ON DELETE CASCADE
);

CREATE TABLE household_consumption (                 -- learned from purchase cycles
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  household_id     uuid NOT NULL,
  category_id      uuid NOT NULL,
  rate_per_day     numeric(10,3) NOT NULL,
  confidence       numeric(4,3) NOT NULL,             -- 0..1, blends with default rate
  observations     int NOT NULL DEFAULT 0,
  updated_at       timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (retailer_id, household_id, category_id),
  FOREIGN KEY (retailer_id, household_id) REFERENCES households (retailer_id, id) ON DELETE CASCADE,
  FOREIGN KEY (retailer_id, category_id)  REFERENCES categories (retailer_id, id) ON DELETE CASCADE
);

CREATE TABLE pantry_items (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  household_id     uuid NOT NULL,
  product_id       uuid,
  category_id      uuid,
  label            text NOT NULL,
  qty_estimate     numeric(12,3),
  unit             unit_measure,
  confirmed_at     timestamptz NOT NULL DEFAULT now(),
  est_runout_on    date,
  FOREIGN KEY (retailer_id, household_id) REFERENCES households (retailer_id, id) ON DELETE CASCADE,
  FOREIGN KEY (retailer_id, product_id)   REFERENCES products (retailer_id, id) ON DELETE SET NULL (product_id),
  FOREIGN KEY (retailer_id, category_id)  REFERENCES categories (retailer_id, id)
);

CREATE TABLE recipes (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  title_en         text NOT NULL,
  title_bn         text,
  servings         smallint NOT NULL,
  tags             text[] NOT NULL DEFAULT '{}',
  allergens        text[] NOT NULL DEFAULT '{}',      -- derived from ingredients, recomputed on save
  instructions     text,
  is_active        boolean NOT NULL DEFAULT true,
  UNIQUE (retailer_id, id)
);

CREATE TABLE recipe_ingredients (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  recipe_id        uuid NOT NULL,
  label            text NOT NULL,
  qty              numeric(10,3) NOT NULL,
  unit             unit_measure NOT NULL,
  category_id      uuid,
  default_product_id uuid,
  FOREIGN KEY (retailer_id, recipe_id)          REFERENCES recipes (retailer_id, id) ON DELETE CASCADE,
  FOREIGN KEY (retailer_id, category_id)        REFERENCES categories (retailer_id, id),
  FOREIGN KEY (retailer_id, default_product_id) REFERENCES products (retailer_id, id)
);

CREATE TABLE meal_plans (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  household_id     uuid NOT NULL,
  starts_on        date NOT NULL,
  days             smallint NOT NULL CHECK (days BETWEEN 1 AND 31),
  generated_list_id uuid,
  created_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE (retailer_id, id),
  FOREIGN KEY (retailer_id, household_id)      REFERENCES households (retailer_id, id) ON DELETE CASCADE,
  FOREIGN KEY (retailer_id, generated_list_id) REFERENCES shopping_lists (retailer_id, id) ON DELETE SET NULL (generated_list_id)
);

CREATE TABLE meal_plan_entries (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  meal_plan_id     uuid NOT NULL,
  recipe_id        uuid NOT NULL,
  day_offset       smallint NOT NULL,
  meal             text NOT NULL,                     -- breakfast|lunch|dinner|snack
  servings         smallint NOT NULL,
  FOREIGN KEY (retailer_id, meal_plan_id) REFERENCES meal_plans (retailer_id, id) ON DELETE CASCADE,
  FOREIGN KEY (retailer_id, recipe_id)    REFERENCES recipes (retailer_id, id)
);

-- =============================================================================
-- 9. Predictive / forecasting
-- =============================================================================
CREATE TABLE external_events (                       -- festivals, holidays, local events
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  name             text NOT NULL,                     -- 'Eid-ul-Fitr', 'Pohela Boishakh'
  kind             text NOT NULL,                     -- festival|holiday|school|promo
  starts_on        date NOT NULL,
  ends_on          date NOT NULL,
  branch_ids       uuid[] NOT NULL DEFAULT '{}'
);

CREATE TABLE weather_daily (
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  branch_id        uuid NOT NULL,
  day              date NOT NULL,
  temp_max_c       numeric(4,1),
  rain_mm          numeric(6,1),
  PRIMARY KEY (retailer_id, branch_id, day),
  FOREIGN KEY (retailer_id, branch_id) REFERENCES branches (retailer_id, id)
);

CREATE TABLE demand_forecasts (
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  branch_id        uuid NOT NULL,
  product_id       uuid NOT NULL,
  day              date NOT NULL,
  yhat             numeric(12,3) NOT NULL,
  yhat_lo          numeric(12,3),
  yhat_hi          numeric(12,3),
  model_version    text NOT NULL,
  generated_at     timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (retailer_id, branch_id, product_id, day),
  FOREIGN KEY (retailer_id, branch_id)  REFERENCES branches (retailer_id, id),
  FOREIGN KEY (retailer_id, product_id) REFERENCES products (retailer_id, id) ON DELETE CASCADE
);

CREATE TABLE reorder_suggestions (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  branch_id        uuid NOT NULL,
  product_id       uuid NOT NULL,
  suggested_qty    numeric(12,3) NOT NULL,
  stockout_on      date,                              -- predicted stockout date
  reason           text NOT NULL,                     -- explainability
  status           text NOT NULL DEFAULT 'open',      -- open|accepted|dismissed
  decided_by       uuid,
  created_at       timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (retailer_id, branch_id)  REFERENCES branches (retailer_id, id),
  FOREIGN KEY (retailer_id, product_id) REFERENCES products (retailer_id, id) ON DELETE CASCADE,
  FOREIGN KEY (retailer_id, decided_by) REFERENCES staff_users (retailer_id, id)
);

CREATE TABLE shopper_predictions (                   -- only for personalization-consented shoppers
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  shopper_id       uuid NOT NULL,
  kind             prediction_kind NOT NULL,
  product_id       uuid,
  category_id      uuid,
  score            numeric(5,4) NOT NULL,
  due_on           date,
  model_version    text NOT NULL,
  created_at       timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (retailer_id, shopper_id)  REFERENCES shoppers (retailer_id, id) ON DELETE CASCADE,
  FOREIGN KEY (retailer_id, product_id)  REFERENCES products (retailer_id, id) ON DELETE CASCADE,
  FOREIGN KEY (retailer_id, category_id) REFERENCES categories (retailer_id, id)
);

CREATE TABLE benchmark_reports (                     -- recipient-scoped; content is k-anonymised (k>=5 retailers)
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  period_start     date NOT NULL,
  period_end       date NOT NULL,
  metrics          jsonb NOT NULL,
  created_at       timestamptz NOT NULL DEFAULT now()
);

-- =============================================================================
-- 10. Kiosk handoff, notifications, privacy requests, audit
-- =============================================================================
CREATE TABLE kiosk_handoff_tokens (                  -- QR: continue kiosk session on phone
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  kiosk_id         uuid NOT NULL,
  token_hash       bytea NOT NULL UNIQUE,             -- QR carries the raw token once
  ai_session_id    uuid,
  list_id          uuid,
  expires_at       timestamptz NOT NULL,              -- +3 min, single use
  claimed_by       uuid,
  claimed_at       timestamptz,
  created_at       timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (retailer_id, kiosk_id)      REFERENCES kiosk_devices (retailer_id, id),
  FOREIGN KEY (retailer_id, ai_session_id) REFERENCES ai_sessions (retailer_id, id) ON DELETE SET NULL (ai_session_id),
  FOREIGN KEY (retailer_id, list_id)       REFERENCES shopping_lists (retailer_id, id) ON DELETE SET NULL (list_id),
  FOREIGN KEY (retailer_id, claimed_by)    REFERENCES shoppers (retailer_id, id) ON DELETE SET NULL (claimed_by)
);

CREATE TABLE notifications (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  shopper_id       uuid NOT NULL,
  channel          text NOT NULL,                     -- push|sms
  template         text NOT NULL,
  payload          jsonb NOT NULL DEFAULT '{}',
  is_marketing     boolean NOT NULL DEFAULT false,    -- requires marketing consent at send time
  status           text NOT NULL DEFAULT 'queued',
  sent_at          timestamptz,
  created_at       timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (retailer_id, shopper_id) REFERENCES shoppers (retailer_id, id) ON DELETE CASCADE
);

CREATE TABLE data_subject_requests (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  shopper_id       uuid,                              -- nulled after delete completes
  type             dsr_type NOT NULL,
  status           dsr_status NOT NULL DEFAULT 'requested',
  artifact_key     text,                              -- encrypted export blob key, short-lived
  requested_at     timestamptz NOT NULL DEFAULT now(),
  completed_at     timestamptz,
  FOREIGN KEY (retailer_id, shopper_id) REFERENCES shoppers (retailer_id, id) ON DELETE SET NULL (shopper_id)
);

CREATE TABLE audit_logs (                            -- append-only
  id               bigserial PRIMARY KEY,
  retailer_id      uuid NOT NULL REFERENCES retailers(id),
  actor_type       text NOT NULL,                     -- shopper|staff|kiosk|system|platform
  actor_id         uuid,
  action           text NOT NULL,                     -- 'pii.unmask','campaign.activate','role.change',...
  entity_type      text,
  entity_id        uuid,
  reason           text,                              -- REQUIRED for pii.unmask (enforced below)
  metadata         jsonb NOT NULL DEFAULT '{}',
  ip_hash          bytea,
  created_at       timestamptz NOT NULL DEFAULT now(),
  CHECK (action <> 'pii.unmask' OR (reason IS NOT NULL AND length(reason) >= 5))
);
CREATE INDEX audit_entity_idx ON audit_logs (retailer_id, entity_type, entity_id, created_at DESC);

CREATE OR REPLACE FUNCTION forbid_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION '% is append-only', TG_TABLE_NAME; END $$;
CREATE TRIGGER audit_logs_append_only    BEFORE UPDATE OR DELETE ON audit_logs
  FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER ai_tool_calls_append_only BEFORE UPDATE ON ai_tool_calls
  FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER consents_append_only      BEFORE UPDATE ON consents
  FOR EACH ROW EXECUTE FUNCTION forbid_mutation();

-- =============================================================================
-- 11. updated_at triggers + Row-Level Security on every tenant table
-- =============================================================================
DO $$
DECLARE t text;
BEGIN
  FOR t IN
    SELECT c.table_name FROM information_schema.columns c
    JOIN information_schema.tables tb
      ON tb.table_name = c.table_name AND tb.table_schema = c.table_schema
    WHERE c.table_schema = 'public' AND c.column_name = 'updated_at'
      AND tb.table_type = 'BASE TABLE'
  LOOP
    EXECUTE format('CREATE TRIGGER %I BEFORE UPDATE ON %I FOR EACH ROW EXECUTE FUNCTION set_updated_at()',
                   t || '_updated_at', t);
  END LOOP;

  FOR t IN
    SELECT c.table_name FROM information_schema.columns c
    JOIN information_schema.tables tb
      ON tb.table_name = c.table_name AND tb.table_schema = c.table_schema
    WHERE c.table_schema = 'public' AND c.column_name = 'retailer_id'
      AND tb.table_type = 'BASE TABLE'
  LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format(
      'CREATE POLICY tenant_isolation ON %I USING (retailer_id = current_retailer_id()) '
      'WITH CHECK (retailer_id = current_retailer_id())', t);
  END LOOP;
END $$;

ALTER TABLE retailers ENABLE ROW LEVEL SECURITY;
ALTER TABLE retailers FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_self ON retailers USING (id = current_retailer_id());

-- -----------------------------------------------------------------------------
-- Roles (passwords supplied by infra, never here)
-- -----------------------------------------------------------------------------
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'smartaisle_app') THEN
    CREATE ROLE smartaisle_app NOLOGIN NOBYPASSRLS;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'smartaisle_platform') THEN
    CREATE ROLE smartaisle_platform NOLOGIN BYPASSRLS;
  END IF;
END $$;

GRANT USAGE ON SCHEMA public TO smartaisle_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO smartaisle_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO smartaisle_app;
REVOKE UPDATE, DELETE ON audit_logs FROM smartaisle_app;
REVOKE UPDATE         ON ai_tool_calls, consents FROM smartaisle_app;
REVOKE INSERT, UPDATE, DELETE ON allergens, platform_admins FROM smartaisle_app;
REVOKE ALL ON platform_admins FROM smartaisle_app;   -- platform admin auth is its own service path
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO smartaisle_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO smartaisle_app;

COMMIT;
