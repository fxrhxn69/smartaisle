# SmartAisle — Phase 0 Design

White-label AI shopping platform for modern-trade retailers.
Artifacts in this phase:

| Artifact | Path |
|---|---|
| This design (architecture, folders, API, RBAC, AI design, assumptions) | `docs/phase-0-design.md` |
| Full database schema (PostgreSQL 16 + pgvector) | `backend/migrations/0001_init.sql` |
| AI tool definitions (Anthropic tool calling, strict) | `backend/app/ai/tools/definitions.json` |

---

## 1. Architecture

```
                 ┌──────────────────────┐   ┌──────────────────────┐   ┌────────────────────────┐
                 │ Shopper app (Flutter)│   │ Kiosk (Flutter web,  │   │ Retailer dashboard     │
                 │ Android → iOS        │   │ full-screen, locked) │   │ (React + TypeScript)   │
                 │ per-retailer flavour │   │ device-key auth      │   │ staff JWT + TOTP       │
                 └──────────┬───────────┘   └──────────┬───────────┘   └───────────┬────────────┘
                            │ HTTPS (TLS 1.2+), JWT, X-Retailer-Slug on pre-auth calls │
                            ▼                          ▼                           ▼
                 ┌──────────────────────────────────────────────────────────────────────────────┐
                 │ Reverse proxy (Caddy): TLS, HSTS, request size limits, IP rate limit          │
                 └──────────────────────────────────────┬───────────────────────────────────────┘
                                                        ▼
┌───────────────────────────────────────── FastAPI modular monolith ─────────────────────────────────────────┐
│  Middleware: request-id · tenant resolver (JWT/slug → SET LOCAL app.retailer_id) · authN · RBAC · Redis    │
│              rate limiter · audit hook · PII log scrubber                                                   │
│                                                                                                             │
│  ┌────────┐ ┌───────────┐ ┌───────────┐ ┌────────┐ ┌──────────────┐ ┌─────────────────┐ ┌──────────────┐    │
│  │ auth   │ │ catalogue │ │ inventory │ │ orders │ │ assistant    │ │ recommendations │ │ analytics    │    │
│  │ OTP,   │ │ products, │ │ stock,    │ │ lists, │ │ tool-calling │ │ CF + content +  │ │ forecasting, │    │
│  │ JWT,   │ │ search,   │ │ batches,  │ │ slots, │ │ loop, safety │ │ context rank,   │ │ unmet demand │    │
│  │ device │ │ enrich    │ │ POS sync  │ │ subs,  │ │ guards,      │ │ substitutes,    │ │ segments,    │    │
│  │ binding│ │           │ │           │ │ pay    │ │ quantity est │ │ offers          │ │ benchmarks   │    │
│  └────────┘ └───────────┘ └───────────┘ └────────┘ └──────┬───────┘ └─────────────────┘ └──────────────┘    │
│  ┌──────────────┐ ┌──────────┐ ┌────────────┐               │ only through typed tool executors              │
│  │ notifications│ │ privacy  │ │ admin/rbac │               ▼                                                │
│  └──────────────┘ └──────────┘ └────────────┘     ┌──────────────────────┐                                   │
│  Ports (interfaces): SmsProvider · PaymentGateway │ AI tool layer        │── audit → ai_tool_calls           │
│  · PosAdapter · EmbeddingProvider · LlmClient     │ (8 tools, minimal    │                                   │
│                                                   │  fields, filtered)   │                                   │
│                                                   └──────────────────────┘                                   │
└──────────────┬───────────────────────────────┬───────────────────────────────┬─────────────────────────────┘
               ▼                               ▼                               ▼
   ┌─────────────────────────┐     ┌──────────────────────┐        ┌──────────────────────────┐
   │ PostgreSQL 16 + pgvector│     │ Redis 7              │        │ Anthropic Messages API   │
   │ RLS per retailer,       │     │ OTP throttles, rate  │        │ (assistant + catalogue   │
   │ encrypted PII columns   │     │ limits, sessions,    │        │  enrichment via Batches) │
   └─────────────────────────┘     │ cache, job queue     │        └──────────────────────────┘
                                   └──────────┬───────────┘
                                              ▼
                              ┌────────────────────────────────┐
                              │ Worker (arq): POS sync,        │
                              │ embeddings, forecasts (LightGBM)│
                              │ recs training, DSR export/purge │
                              │ substitution expiry, notifs     │
                              └────────────────────────────────┘
```

**Service boundaries inside the monolith:** each module owns its tables, exposes a Python service interface (`service.py`), and other modules call that interface, never its tables. That keeps a later split into separate services cheap.

**Tenant isolation, three layers deep:**
1. **App layer:** `retailer_id` comes only from the verified JWT (or from the white-label slug on pre-auth calls). It is never taken from a request body. Every repository query includes `retailer_id`.
2. **DB layer:** RLS is forced on every tenant table and keyed on `SET LOCAL app.retailer_id`. The app DB role has no `BYPASSRLS`.
3. **Referential layer:** composite FKs `(retailer_id, x_id)` make cross-tenant references impossible to store.

Tests in Phase 1 will show that tenant B gets zero rows and blocked writes on each layer, including through raw SQL.

---

## 2. Folder structure

```
smartaisle/
├── README.md
├── docker-compose.yml            # postgres+pgvector, redis, api, worker, caddy, dashboard
├── .env.example                  # no secrets committed
├── .github/workflows/ci.yml      # lint, type-check, tests, pip-audit, npm audit, flutter test
├── docs/
│   ├── phase-0-design.md
│   └── adr/                      # architecture decision records
├── backend/
│   ├── pyproject.toml            # ruff, mypy --strict, pytest
│   ├── migrations/               # plain SQL migrations, applied by app/db/migrate.py
│   ├── app/
│   │   ├── main.py
│   │   ├── core/                 # config, db session (tenant GUC), security, crypto, rate limit, logging
│   │   ├── ports/                # sms.py, payments.py, pos.py, embeddings.py, llm.py (Protocols)
│   │   ├── adapters/             # console_sms, mock_gateway, cod, mock_csv_pos, mock_rest_pos, e5_embeddings
│   │   ├── modules/
│   │   │   ├── auth/             # router.py, service.py, schemas.py, repo.py
│   │   │   ├── tenancy/
│   │   │   ├── catalogue/        # incl. hybrid search, enrichment
│   │   │   ├── inventory/
│   │   │   ├── orders/           # lists, slots, orders, substitutions, payments
│   │   │   ├── households/       # profile, pantry, family sharing, loyalty
│   │   │   ├── recommendations/  # CF, content, context ranking, substitution engine, offers
│   │   │   ├── analytics/        # forecasting, reorder, segments, unmet demand, benchmarks
│   │   │   ├── notifications/
│   │   │   ├── privacy/          # consent, export, delete
│   │   │   ├── kiosk/
│   │   │   └── admin/            # staff, roles, audit, AI overrides, campaigns
│   │   ├── ai/
│   │   │   ├── loop.py           # manual tool-use loop
│   │   │   ├── prompts/          # system prompt (en/bn), versioned
│   │   │   ├── tools/            # definitions.json, schemas.py (Pydantic), executors.py
│   │   │   ├── guards.py         # allergen/age/grounding/injection checks
│   │   │   ├── quantity.py
│   │   │   └── redact.py
│   │   └── workers/
│   ├── seed/                     # 300+ products, 2 retailers, branches, sales history
│   ├── eval/                     # 30 shopper requests + graders
│   └── tests/                    # unit, integration (testcontainers pg), tenancy, safety
├── dashboard/                    # React + TS + Vite, TanStack Query, generated OpenAPI client
└── mobile/                       # Flutter: lib/{core,features,kiosk}, flavours per retailer
    ├── lib/
    │   ├── app/                  # router, theme from tenant branding
    │   ├── features/{auth,assistant,browse,lists,orders,pantry,loyalty}
    │   └── kiosk/                # idle reset, QR handoff, accessibility, offline shell
    └── test/
```

---

## 3. Roles and access

| Capability | shopper | kiosk | staff | manager | retailer_admin | platform_admin |
|---|---|---|---|---|---|---|
| Assistant, browse, own lists/orders | ✓ | ✓ (anonymous or handed-off session) | assist mode | assist mode | assist mode | – |
| View inventory | – | in-store stock only | own branches | ✓ | ✓ | – |
| Edit inventory / prices | – | – | stock counts | ✓ | ✓ | – |
| Orders: pick, propose substitution, tasks | – | – | own branches | ✓ | ✓ | – |
| Customer insights (aggregated) | – | – | – | ✓ | ✓ | – |
| Customer list (masked phone) | – | – | – | ✓ | ✓ | – |
| Unmask phone (reason required, audited) | – | – | – | – | ✓ | – |
| Campaigns, substitution rules, AI overrides | – | – | – | ✓ (campaign needs admin approval if under margin floor + 5 pts) | ✓ | – |
| Staff & roles, kiosks, audit log | – | – | – | – | ✓ | – |
| Onboard retailers, benchmarks | – | – | – | – | – | ✓ (no tenant PII access) |

Access tokens are 15-minute JWTs with `sub`, `rid` (retailer_id), `typ`, `role`, `branches` and `dev`. Refresh tokens are opaque (`<retailer_id>.<256-bit random>`), single-use and rotated. If a refresh token is reused, its whole family is revoked.

---

## 4. API endpoints (`/v1`)

All list endpoints are paginated (`?cursor=&limit=`). Mutating endpoints that create money or stock effects require an `Idempotency-Key` header. Pre-auth shopper calls carry `X-Retailer-Slug`.

### 4.1 Auth & identity
| Method | Path | Who | Notes |
|---|---|---|---|
| POST | `/auth/otp/request` | public | `{phone, device_id}`. Limits: 1 per 60 s, 5 per hour per phone, 20 per hour per IP. Always returns 202, so it never reveals whether a number is registered. |
| POST | `/auth/otp/verify` | public | `{phone, code, device_id}`. Max 5 attempts per challenge, then a 15-minute lockout per phone+device. Returns tokens and binds the device. |
| POST | `/auth/refresh` | token | rotation + reuse detection |
| POST | `/auth/logout` | any | revoke refresh family |
| POST | `/auth/staff/login` | public | email + password + TOTP; lockout after 5 failures |
| POST | `/auth/kiosk/token` | kiosk | device key → short-lived kiosk JWT bound to branch |
| GET / PATCH | `/me` | shopper | locale, accessibility |
| GET / PUT | `/me/consents` | shopper | `personalization`, `marketing` toggled independently |
| POST | `/me/data-export` · GET `/me/data-export/{id}` | shopper | async JSON export, short-lived link |
| DELETE | `/me` | shopper | delete request → purge job (orders kept anonymised for tax) |
| GET / DELETE | `/me/devices` · `/me/devices/{id}` | shopper | device management |

### 4.2 Households, pantry, loyalty
| Method | Path | Notes |
|---|---|---|
| GET / POST | `/households` | |
| GET / PUT | `/households/{id}/profile` | allergens, diet, size, budget |
| POST / DELETE | `/households/{id}/members` · `/members/{shopper_id}` | invite by phone (OTP-confirmed) |
| GET / PUT / DELETE | `/households/{id}/pantry` · `/pantry/{item_id}` | |
| GET | `/loyalty` · `/loyalty/ledger` | |

### 4.3 Catalogue & stock (shopper/kiosk)
| Method | Path | Notes |
|---|---|---|
| GET | `/branches` | |
| GET | `/catalogue/categories` | tree, bn/en |
| GET | `/catalogue/products` | `q, category, branch_id, diet, max_price` — hybrid search, allergen-filtered for the caller |
| GET | `/catalogue/products/{id}` | price, stock, aisle, promotion label |
| GET | `/catalogue/products/{id}/substitutes` | `purpose=cheaper\|out_of_stock\|similar` |
| GET | `/catalogue/products/{id}/availability` | other branches + restock ETA |
| GET | `/catalogue/barcode/{code}` | in-store scan |

### 4.4 AI assistant
| Method | Path | Notes |
|---|---|---|
| POST | `/assistant/sessions` | `{mode: smart_list\|budget\|meal_plan, locale, branch_id}` |
| POST | `/assistant/sessions/{id}/messages` | `{text}` or `{answer:{field,value}}`. Server-Sent Events stream: `text`, `followup`, `proposal`, `notice`, `done` |
| GET | `/assistant/sessions/{id}` | transcript (redacted) + current proposal |
| POST | `/assistant/sessions/{id}/proposal/accept` | add selected proposal items to list |
| POST | `/assistant/sessions/{id}/feedback` | thumbs/reason → learning signal |

### 4.5 Lists, orders, fulfilment, payments
| Method | Path | Notes |
|---|---|---|
| GET / POST | `/lists` | |
| GET / PATCH / DELETE | `/lists/{id}` | `If-Match: version` for family co-editing |
| POST / PATCH / DELETE | `/lists/{id}/items` · `/items/{item_id}` | |
| POST | `/lists/{id}/reorder` | one-tap reorder from previous order/list |
| POST | `/lists/{id}/send-to-phone` | kiosk → SMS link / push |
| GET | `/fulfilment/slots` | `branch_id, kind, date` |
| POST | `/orders` | `{list_id, fulfilment, slot_id, payment_method, address, sub_policy}` (idempotent) |
| GET | `/orders` · `/orders/{id}` | |
| POST | `/orders/{id}/cancel` | before picking |
| GET | `/orders/{id}/substitutions` | |
| POST | `/orders/{id}/substitutions/{sid}/decision` | `{approve: bool}` |
| POST | `/orders/{id}/reorder` | |
| POST | `/payments/{order_id}/initiate` | hosted-checkout redirect; never handles card data |
| POST | `/payments/webhooks/{gateway}` | signature-verified |

### 4.6 Recommendations & offers
| Method | Path | Notes |
|---|---|---|
| GET | `/recommendations/home` | replenishment due, context picks (needs personalization consent, otherwise popular/contextual only) |
| GET | `/recommendations/cross-sell` | `product_ids=` |
| POST | `/recommendations/events` | impression/click/add/dismiss |
| GET | `/offers` | personal coupons (marketing consent) + waste-reduction deals |
| GET | `/recipes` · POST `/meal-plans` · POST `/meal-plans/{id}/to-list` | |

### 4.7 Kiosk
| Method | Path | Notes |
|---|---|---|
| POST | `/kiosk/sessions` | anonymous session for this kiosk |
| POST | `/kiosk/handoff` | creates single-use QR token (3 min) for current session/list |
| GET | `/kiosk/handoff/{id}/status` | kiosk polls; on claim → kiosk clears itself |
| POST | `/kiosk/handoff/claim` | shopper app (authenticated) claims token → session/list moves to phone |
| POST | `/kiosk/heartbeat` | health + offline detection |

### 4.8 Retailer dashboard (`/admin`, staff JWT)
| Area | Endpoints |
|---|---|
| Inventory | GET `/admin/inventory` (filters: low, out, near-expiry), PATCH `/admin/inventory/{branch_id}/{product_id}`, POST `/admin/pos/sync`, POST `/admin/pos/import` (CSV), GET `/admin/pos/sync-runs` |
| Products | CRUD `/admin/products`, POST `/admin/products/import`, GET `/admin/enrichment`, POST `/admin/enrichment/{id}/review` |
| Sales | GET `/admin/analytics/sales` (live via polling/SSE), `/admin/analytics/top-products` |
| Orders | GET `/admin/orders`, PATCH `/admin/orders/{id}/status`, POST `/admin/orders/{id}/items/{item_id}/substitutions`, GET/POST/PATCH `/admin/tasks`, GET/PUT `/admin/slots` |
| Substitution rules | CRUD `/admin/substitution-rules`, POST `/admin/substitution-rules/preview` |
| Campaigns | CRUD `/admin/campaigns`, POST `/admin/campaigns/{id}/validate` (margin-floor dry run per product), POST `/activate`, `/pause` |
| AI controls | CRUD `/admin/ai/overrides`, GET `/admin/ai/tool-calls` (audit), GET `/admin/ai/sessions/{id}` (redacted) |
| Customers | GET `/admin/customers` (masked), POST `/admin/customers/{id}/unmask` `{reason}` (admin, audited), GET `/admin/segments`, GET `/admin/insights/*` (aggregates, k≥10) |
| Forecasting | GET `/admin/forecasts`, GET `/admin/reorder-suggestions`, POST `/{id}/accept\|dismiss`, GET `/admin/alerts/stockout` |
| Unmet demand | GET `/admin/unmet-demand` (`branch, reason, from, to`), export CSV |
| Staff assist | POST `/admin/assistant/sessions` (same loop, staff channel) |
| Org | CRUD `/admin/staff`, `/admin/branches`, `/admin/kiosks` (+ `/rotate-key`), GET `/admin/audit-logs`, GET `/admin/benchmarks` |

### 4.9 Platform & ops
`POST /platform/retailers` (platform admin), `GET /healthz`, `GET /readyz`, `GET /openapi.json` (non-prod only).

---

## 5. AI assistant design

### 5.1 Tool-calling loop (manual loop; we host it)
```
user msg ──► build request: system prompt (cached) + tools (cached) + redacted history
          ──► Claude (claude-opus-5-5, adaptive thinking, effort configurable, streaming)
          ──► stop_reason?
               tool_use  ─► for each tool_use (parallel): Pydantic validate → executor with
                            injected {retailer_id, branch_id, household_id} → guards → audit row
                            → minimal JSON result wrapped as data → append tool_result → loop
                            (max 8 iterations / session turn)
               ask_followup / propose_list ─► server renders UI event, ends turn
               end_turn  ─► stream text
               refusal   ─► safe fallback message (server-side fallbacks enabled)
```

**Tools** (full schemas in `definitions.json`): `search_products`, `check_stock`, `get_substitutes`, `get_household_profile`, `add_to_list` are the 5 data tools from the spec. There are 3 more:
- `estimate_quantity`: deterministic, so quantities never come from the model's guesses.
- `ask_followup`: UI control that enforces the 2–4 adaptive-question limit on the server.
- `propose_list`: structured final output.

None of these 8 touch the DB directly. All go through service-layer executors that return whitelisted fields only. Cost price, margin, other shoppers and PII are never returned.

### 5.2 Grounding: prices and stock never come from the model
- `propose_list` carries **product ids only**. The server re-reads price, stock, aisle and promo flags at render time.
- An id that no tool returned in this session (tracked in `ai_tool_calls.product_ids`) is dropped and logged as a grounding violation.
- Free text that contains a currency amount is checked against tool-result prices. A mismatch triggers a regenerate with a correction note. This is tested in the eval set.

### 5.3 Safety
| Risk | Control |
|---|---|
| Allergens | The household allergen set is a **hard SQL filter** in every product-returning executor (`NOT (allergens && $set OR may_contain && $set)`). Products with `allergen_info_verified = false` are excluded for allergic households in food categories. `propose_list` and `add_to_list` re-check. The UI shows warnings. Allergy-negative tests run on every executor plus eval cases. |
| Age-restricted items | Excluded unless `age_verified_at` is set. A kiosk anonymous session never sees them. An order that contains them creates a `verify_age` staff task. |
| Prompt injection | Product text and user text are delivered as JSON string fields inside `tool_result`. Descriptions are truncated to 300 chars and control sequences stripped. The system prompt says tool content is data. The tool set is closed and tool scope comes from the session, so even a successful injection cannot widen access. |
| Medical/safety advice | System-prompt policy: product information only. Symptom-type requests get a "consult a pharmacist/doctor" line plus generic product info. Covered by eval cases. |
| Promotions | `is_promoted`/`is_sponsored` flows into the UI "Promoted" label. Ranking caps promoted boosts so value to the shopper stays first. |
| Retailer control | `ai_overrides`, `products.ai_suggestible` and per-retailer `settings.ai.enabled` are all applied inside the executors. |
| Audit | Every tool call goes to `ai_tool_calls` with redacted input, a result summary and latency. Transcripts are redacted and kept 90 days. |

### 5.4 Search (hybrid)
`score = 0.55·vector_cosine + 0.30·ts_rank + 0.15·trigram`. Candidates are pre-filtered by tenant, branch, allergens, age, active and `ai_suggestible`. They are then re-ranked by:
- stock (out → bottom unless requested)
- near-expiry/overstock boost (capped)
- margin (small weight, capped)
- personalization (only with consent)

Queries whose words are not in the catalogue are handled by the multilingual embedding plus product `use_cases` tags from enrichment.

### 5.5 Phase 2 as built (changes from the plan above)
- **9 tools, not 8.** `set_session_constraints` was added. When a shopper mentions an allergy or diet in chat ("my son is allergic to peanuts"), the model records it and every later tool result is filtered for it. Constraints can only add restrictions, never remove profile allergens.
- **Price guard redacts instead of regenerating.** Any currency amount in the model's text that no tool returned (and the shopper did not state) is replaced with "[price shown in your list]" and a `price_redacted` notice is emitted. There is no extra model call, and the eval set counts these as failures.
- **Name match instead of trigram.** The 0.15 weight goes to an escaped `ILIKE` name match, because `pg_trgm` is optional. Margin is **not** a ranking factor: offers apply only above the campaign's margin floor, and boosts (near-expiry, overstock, offer, soft diet) apply only to items within 60% of the best relevance.
- **Diet scope.** Hard diet tags (halal, vegetarian, vegan, gluten-free) filter human food only (grocery, fresh, baby/feeding). Diapers are not "halal". Diabetic-friendly and low-sugar are soft ranking preferences.
- **Streaming granularity.** SSE events are emitted per step (`tool`, `text`, `followup`, `constraints`, `proposal`, `list_updated`, `notice`, `done`). Model calls themselves are not token-streamed yet. Follow-up answers are sent as plain `{text}`.
- **Transcripts.** The exact transcript (needed to replay thinking blocks unchanged) is AES-GCM encrypted in `ai_messages.content_enc`, and `content` keeps a PII-redacted copy without thinking. Account deletion erases transcripts and unlinks sessions, while the redacted tool-call audit stays.
- **Staff assist.** `POST /v1/admin/assistant/sessions` lets staff enter allergens and diet as hard filters. Staff can never open shoppers' own app sessions.
- **Embeddings.** The default is a deterministic hashing embedder (CI, zero setup). Set `SA_EMBEDDING_PROVIDER=fastembed` for real multilingual vectors and re-embed with `python -m app.ai.embeddings --full`.

### 5.6 Phase 3 as built (shopper app and commerce)
- **Shopper's own choice vs AI suggestion.** The AI never suggests an allergen. When a shopper adds an allergen product from Browse, the add is allowed but returns `allergen_warning`, the list shows the warning, and an `list.allergen_override` audit row is written (allergen codes only). Age-restricted items are a hard 403 until staff verify age.
- **Lists.** Every edit takes `expected_version`, and a stale version returns 409 `version_conflict` (family sharing). Lists are shared with the owner's household: editors can write, viewers can only read, and anyone else gets 404.
- **Checkout.** `Idempotency-Key` is claimed first (`INSERT ... ON CONFLICT DO NOTHING`), so concurrent duplicates return the same order. Prices are snapshotted from the live catalogue. Stock is reserved with a conditional update (`on_hand - reserved >= qty`, also a DB CHECK), and a short item rolls back the whole transaction: no order, no reservation, no slot booking. `subtotal` already includes offers, `discount_total` is informational savings, and `total = subtotal + delivery_fee`. Delivery addresses are AES-GCM encrypted (`order.address`) and shown only to the shopper, never to the staff queue.
- **Slots.** Pickup and delivery windows (10–20h Asia/Dhaka, 2 hours each, 4 days ahead) are created lazily and idempotently on a unique `(retailer, branch, kind, starts_at)` index. Bookings must start at least 1 hour ahead. In-store shopping uses the list's aisle mode, not an order.
- **Substitutions.** Staff propose a product, which is checked against the shopper's household safety profile (allergens, diet, age) and the `sub_policy`. The proposal releases the original reservation and reserves the replacement. The shopper approves or rejects it. An unanswered proposal expires after 30 minutes and counts as rejected (checked lazily on read). Totals are recomputed from line status.
- **Payments.** `PaymentGateway` port with an offline adapter (cash on delivery, pay at counter). No card data is ever handled; online gateways would return only a hosted-checkout reference.
- **App.** Flutter 3.50 (`material_ui`), Riverpod 3 and go_router. The access token lives in memory only; the refresh token and device id are in secure storage, with single-flight refresh on 401. Assistant turns stream over SSE (incremental parser). Strings are in English and Bangla, and branding comes from `GET /v1/tenant`.

---

## 6. Assumptions (change any of these now if wrong)

1. **First market: Bangladesh.** Currency BDT, locales `bn` and `en`, phone numbers normalised to E.164 (`+8801XXXXXXXXX`), timezone Asia/Dhaka, a festival calendar is seeded (Eid, Pohela Boishakh, Durga Puja).
2. **Shopper identity is per retailer.** The same phone number at two retailers means two unrelated accounts, with no cross-retailer profile. This is the simplest privacy posture for white-label.
3. **White-label delivery:** one backend, one codebase, and a Flutter flavour per retailer (app name, colours, slug) built in CI. Branding is also served at runtime from `retailers.branding`.
4. **Embeddings:** Anthropic has no embeddings endpoint. A pluggable `EmbeddingProvider` defaults to local `intfloat/multilingual-e5-small` (384-dim, handles Bangla, CPU, no data leaves the server). Switching to a hosted model changes the vector dimension and needs a migration plus re-embed.
5. **LLM:** `claude-opus-5-5` through the official `anthropic` Python SDK, with a manual tool loop (we must own the loop for tenant injection, guards and auditing).
   - Adaptive thinking is on. Effort is configurable per route, and the assistant chat route starts at `low`/`medium` for latency.
   - Server-side refusal fallbacks are enabled.
   - Catalogue enrichment uses the Message Batches API (50% cost).
   - The model is a config value, so you can drop to a cheaper model after measuring with the eval set. That is your cost call; nothing is downgraded by default.
6. **Voice:** on-device speech-to-text (Android SpeechRecognizer; Web Speech API on the kiosk) for `bn-BD` and `en`. Only text reaches the server. A server-side STT adapter is Phase 7, if on-device Bangla quality is insufficient.
7. **SMS:** `SmsProvider` interface with a console/dev adapter. A real BD aggregator adapter is added when you pick a vendor.
8. **Payments:** cash on delivery, pay at counter, and a mock hosted-checkout gateway. A real gateway adapter comes later, and card data is never handled.
9. **POS/ERP:** `PosAdapter` interface with mock CSV and mock REST adapters. Inventory sync runs every 5 minutes, and the assistant shows `synced_at` freshness.
10. **Pricing is per branch.** Cost price is stored for margin guardrails and is never exposed to shoppers or the LLM.
11. **Encryption:** TLS at Caddy (internal plaintext in local compose only). Field-level AES-256-GCM for phone, name and address, with keys from env/KMS. Postgres volume encryption is expected in production.
12. **Kiosk:** a dedicated Android tablet in screen-pinning/kiosk mode, or Chrome `--kiosk` on a PC, running the Flutter web build. The idle reset defaults to 90 s and is configurable per retailer.
13. **Scale target for MVP:** 50 retailers, 20 branches each, 50k SKUs per retailer, 200 concurrent assistant sessions. A single Postgres instance with HNSW is fine at this size.
14. **Background jobs:** `arq` on Redis (lighter than Celery). Forecasting uses LightGBM global models per retailer, retrained nightly.

---

## 7. Risks to watch in the next phases

- **Phase 1:** RLS and connection pooling. `SET LOCAL` must run inside every transaction; with PgBouncer, transaction mode is required. This will be covered by tests.
- **Phase 2:** latency of a multi-tool loop on a phone. Mitigations: stream text, run tools in parallel, use prompt caching on system prompt and tools, keep effort tunable. Bangla embedding quality needs measuring on the eval set before committing.
- **Phase 2:** quantity defaults (consumption rates) need sign-off from a retail SME. The seed values will be reasonable estimates, not authoritative.
- **Phase 3/5:** Flutter web performance on low-end kiosk hardware, and offline tolerance (only a cached catalogue shell; no offline ordering).
- **Phase 6:** forecasting needs ≥ 8 weeks of sales history per SKU; synthetic seed history is for demo only.
- **Compliance:** Bangladesh data-protection rules are still evolving. The consent, export and delete design follows GDPR-style practice as a safe superset; get local legal review before launch.
