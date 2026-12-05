# SmartAisle

A white-label AI shopping assistant platform for modern-trade retailers. It has three parts: a shopper app (Flutter), an in-store kiosk (Flutter web) and a retailer dashboard (React). The backend is a FastAPI modular monolith on PostgreSQL with pgvector and Redis, and the assistant uses the Anthropic API with tool calling.

| Phase | Status |
|---|---|
| 0: Architecture, schema, API list, AI tool definitions | done: [docs/phase-0-design.md](docs/phase-0-design.md) |
| 1: Backend foundation (tenancy, OTP auth, roles, catalogue, inventory, seed, tests) | done |
| 2: AI assistant (hybrid search, follow-ups, quantities, substitutes, tool loop, safety guards, 30-case eval set) | done |
| 3: Shopper app (Flutter: OTP login, consents, assistant chat, browse, list, checkout, orders, substitutions, reorder, profile, bn/en) + commerce API | done |
| 4–7 | pending |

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

### Try the assistant
Set `SA_ANTHROPIC_API_KEY` (or the SDK's own `ANTHROPIC_API_KEY`). Without a key the API still runs, and the assistant replies with a polite "busy" notice.
```bash
# with the access token and device id from above:
curl -X PUT localhost:8000/v1/households/me/profile -H "Authorization: Bearer <t>" -H "X-Device-Id: <d>"      -H "Content-Type: application/json" -d '{"adults":2,"children":1,"allergens":["peanut"],"diet_tags":["halal"]}'
curl -X POST localhost:8000/v1/assistant/sessions -H "Authorization: Bearer <t>" -H "X-Device-Id: <d>"      -H "Content-Type: application/json" -d '{"branch_id":"<branch>","locale":"en"}'
curl -N -X POST localhost:8000/v1/assistant/sessions/<session>/messages -H "Authorization: Bearer <t>"      -H "X-Device-Id: <d>" -H "Content-Type: application/json" -d '{"text":"my kitchen tap is leaking"}'
# Server-Sent Events: tool, text, followup, constraints, proposal, list_updated, notice, done
# Answer a follow-up by sending another message; accept with POST .../proposal/accept
```

### Shopper app (Flutter, `apps/shopper`)
Needs Flutter stable (3.50+). One build per retailer: the slug and API URL are compile-time settings.
```bash
cd apps/shopper
flutter pub get
flutter run -d chrome --web-port 5300   --dart-define=API_URL=http://localhost:8000 --dart-define=RETAILER_SLUG=demo-mart
# Android emulator: --dart-define=API_URL=http://10.0.2.2:8000
```
`scripts/dev_server.py` already allows the `http://localhost:5300` origin. With Docker, add it to `SA_CORS_ORIGINS`. Log in with any `01XXXXXXXXX` number and use the OTP printed in the server console. Branding (name, colour) comes from `GET /v1/tenant`.

### Try checkout (API)
```bash
curl -X POST localhost:8000/v1/lists/active/items -H "Authorization: Bearer <t>" -H "X-Device-Id: <d>"      -H "Content-Type: application/json" -d '{"branch_id":"<branch>","product_id":"<product>","quantity":2}'
curl "localhost:8000/v1/fulfilment/slots?branch_id=<branch>&kind=pickup" -H "Authorization: Bearer <t>" -H "X-Device-Id: <d>"
curl -X POST localhost:8000/v1/orders -H "Authorization: Bearer <t>" -H "X-Device-Id: <d>" -H "Idempotency-Key: $(uuidgen | tr -d -)"      -H "Content-Type: application/json"      -d '{"list_id":"<list>","fulfilment":"pickup","slot_id":"<slot>","payment_method":"pay_at_counter","sub_policy":"ask_me"}'
```

## Test
```bash
cd backend
pytest -o addopts="" -q          # 118 tests; uses SA_TEST_ADMIN_DSN if set, otherwise embedded Postgres
ruff check app seed tests eval scripts && mypy app seed eval
pip-audit --skip-editable
```
```bash
cd apps/shopper && flutter analyze && flutter test   # 14 tests: SSE parser, models, chat state, routing, widgets
```
The tests never call the real model: they use a scripted fake LLM, plus a mocked HTTP transport for the Anthropic adapter.

### Evaluation set (real model, billed)
`backend/eval/cases.jsonl` holds 30 shopper requests. They cover grocery, hardware, gifts, baby, pet, stationery and electronics, in Bangla and English, plus allergy, diet, budget, unmet need, medical, prompt-injection and age-gated cases. Deterministic graders in `eval/graders.py` check:
- follow-ups (2–4 for vague needs)
- grounding
- no allergens
- department fit
- budget
- reporting of unmet needs
- medical disclaimer
- no dosage advice
- no prompt leak
- no unverified prices
- Bangla replies
```bash
python -m eval.run --local --yes            # roughly 3-8 model calls per case; results in eval/results/
python -m eval.run --local --yes --case E05 --effort low
```

## Layout
```
backend/
  app/core/        config, crypto (AES-GCM + HMAC), db (tenant transactions), security (JWT/argon2/TOTP),
                   rate limiting, errors, PII-scrubbing logs, FastAPI deps (auth, RBAC, tenant DB)
  app/ports/       SmsProvider, PosAdapter, PaymentGateway interfaces
  app/adapters/    console SMS (dev), mock CSV POS, offline payments (COD / pay at counter)
  app/modules/     auth, me (consent/export/delete), catalogue, inventory, admin, households, lists, assistant,
                   tenant (public white-label config), orders (slots, checkout, cancel, substitutions, reorder)
  app/ai/          engine (tool loop), llm (Anthropic adapter), tools/ (definitions.json, schemas, executor),
                   search (hybrid), substitutes, quantity, embeddings, guards (price check), sanitize, prompts
  app/db/migrate.py  SQL migration runner
  migrations/      0001_init.sql (full schema + RLS), 0002_preauth_functions.sql, 0003_assistant.sql,
                   0004_shopper_commerce.sql
  eval/            30-case assistant evaluation set, graders, runner
  seed/            catalogue definition + deterministic seeder
  scripts/dev_server.py
  tests/           unit, tenancy, auth, catalogue/safety, inventory/admin, privacy/seed,
                   ai unit, ai search/safety, assistant end-to-end, anthropic adapter, eval set, shopper commerce
apps/shopper/      Flutter shopper app (Android + web)
  lib/src/api/     HTTP client (refresh rotation, device binding), SSE parser, secure token store
  lib/src/state/   Riverpod providers (session, tenant, branch, active list, orders), assistant chat controller
  lib/src/screens/ login/consent/branch, home tabs, assistant, browse, list, checkout, orders, profile
  test/            SSE, models, chat state, routing, widget tests
docs/              design docs
infra/Caddyfile    TLS reverse proxy
```
