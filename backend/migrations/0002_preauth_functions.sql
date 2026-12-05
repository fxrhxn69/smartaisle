-- Pre-authentication lookups that must run before a tenant context exists.
-- SECURITY DEFINER functions owned by the migration role (bypasses RLS) that
-- expose the MINIMUM needed: never a row from another tenant's data tables.
BEGIN;

CREATE OR REPLACE FUNCTION resolve_retailer(p_slug text)
RETURNS TABLE (id uuid, status record_status, settings jsonb, default_locale text, timezone text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public AS $$
  SELECT r.id, r.status, r.settings, r.default_locale, r.timezone
  FROM retailers r WHERE r.slug = lower(p_slug)
$$;

REVOKE ALL ON FUNCTION resolve_retailer(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION resolve_retailer(text) TO smartaisle_app;

COMMIT;
