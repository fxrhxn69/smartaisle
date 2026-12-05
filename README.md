# SmartAisle

A white-label AI shopping assistant platform for modern-trade retailers. It has three parts: a shopper app (Flutter), an in-store kiosk (Flutter web) and a retailer dashboard (React). The backend is a FastAPI modular monolith on PostgreSQL with pgvector and Redis, and the assistant uses the Anthropic API with tool calling.

| Phase | Status |
|---|---|
| 0: Architecture, schema, API list, AI tool definitions | done: [docs/phase-0-design.md](docs/phase-0-design.md) |
| 1: Backend foundation (tenancy, OTP auth, roles, catalogue, inventory, seed, tests) | done |
| 2–7 | pending |

## Run it

### Option A: Docker (recommended)
```bash
cp .env.example .env        # then replace every secret (generation commands are inside the file)
docker compose up --build   # API at https://localhost (Caddy local CA), docs at https://localhost/docs
```
The `migrate` container applies `backend/migrations/*.sql`, creates the non-privileged `sa_app` login role and seeds the demo data when `SA_SEED_DEMO=1`.

### Option B: no Docker (local dev)
```bash
cd backend
python -m venv .venv && .venv/Scripts/activate      # Windows; use source .venv/bin/activate on macOS/Linux
pip install -e ".[dev,localdb]"
python scripts/dev_server.py                        # http://127.0.0.1:8000/docs
```
This option uses an embedded Postgres 16 with pgvector (`pgserver`) and in-memory Redis. OTP codes are printed to the console.

### Demo data
- **Retailers:** `demo-mart` (3 branches) and `city-grocer` (2 branches).
- **Products:** 470 per retailer across 10 departments, with branch prices, in/low/out stock, aisles and expiry batches.
- **Staff logins:** `admin@<slug>.example`, `manager@<slug>.example` and `staff@<slug>.example`. The password is `SA_SEED_STAFF_PASSWORD`, or the dev default in `backend/seed/seed.py`.

### Try the API
```bash
# 1. Request an OTP (shopper app sends the retailer slug before login)
curl -X POST localhost:8000/v1/auth/otp/request -H "X-Retailer-Slug: demo-mart" \
     -H "Content-Type: application/json" -d '{"phone":"01711223344","device_id":"my_test_device_0001"}'
# 2. Verify with the printed code -> access_token + refresh_token
curl -X POST localhost:8000/v1/auth/otp/verify -H "X-Retailer-Slug: demo-mart" \
     -H "Content-Type: application/json" -d '{"phone":"01711223344","code":"<code>","device_id":"my_test_device_0001"}'
# 3. Authenticated calls must send BOTH the token and the bound device id
curl "localhost:8000/v1/catalogue/products?branch_id=<id from /v1/branches>&q=leaking%20tap" \
     -H "Authorization: Bearer <access_token>" -H "X-Device-Id: my_test_device_0001"
```

## Test
```bash
cd backend
pytest -o addopts="" -q          # 69 tests; uses SA_TEST_ADMIN_DSN if set, otherwise embedded Postgres
ruff check app seed tests && mypy app seed
pip-audit --skip-editable
```

## Layout
```
backend/
  app/core/        config, crypto (AES-GCM + HMAC), db (tenant transactions), security (JWT/argon2/TOTP),
                   rate limiting, errors, PII-scrubbing logs, FastAPI deps (auth, RBAC, tenant DB)
  app/ports/       SmsProvider, PosAdapter interfaces
  app/adapters/    console SMS (dev), mock CSV POS
  app/modules/     auth, me (consent/export/delete), catalogue, inventory, admin
  app/db/migrate.py  SQL migration runner
  app/ai/tools/definitions.json   assistant tool schemas (implemented in Phase 2)
  migrations/      0001_init.sql (full schema + RLS), 0002_preauth_functions.sql
  seed/            catalogue definition + deterministic seeder
  scripts/dev_server.py
  tests/           unit, tenancy, auth, catalogue/safety, inventory/admin, privacy/seed
docs/              design docs
infra/Caddyfile    TLS reverse proxy
```
