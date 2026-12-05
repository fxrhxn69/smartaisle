"""Run the 30-case evaluation set against the REAL model. This calls the Anthropic API and is billed,
so it refuses to start without --yes.

    python -m eval.run --local --yes               # embedded dev DB (same data as scripts/dev_server.py)
    python -m eval.run --yes                       # DB/secrets from SA_* environment variables
    python -m eval.run --local --yes --case E05 --effort low

Each case: a fresh shopper logs in (OTP), saves the case's household profile, opens a session and sends
the request; follow-up questions are answered from the case's `answers` (by field, else `default`).
Results go to eval/results/<timestamp>.json; the console shows a per-case pass rate.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import fakeredis
import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.config import Settings  # noqa: E402
from app.core.db import anon_tx, tenant_tx  # noqa: E402
from app.main import build_services, create_app  # noqa: E402
from eval.graders import Transcript, grade, load_cases  # noqa: E402

MAX_TURNS = 6


async def login(client: httpx.AsyncClient, services: Any, slug: str) -> dict[str, str]:
    phone = f"+88017{uuid.uuid4().int % 90_000_000 + 10_000_000}"
    device = "eval_" + uuid.uuid4().hex
    h = {"X-Retailer-Slug": slug}
    r = await client.post("/v1/auth/otp/request", json={"phone": phone, "device_id": device}, headers=h)
    r.raise_for_status()
    code = services.sms.last_to(phone).split("code is ")[1][:6]
    r = await client.post("/v1/auth/otp/verify", json={"phone": phone, "code": code, "device_id": device}, headers=h)
    r.raise_for_status()
    return {"Authorization": f"Bearer {r.json()['access_token']}", "X-Device-Id": device,
            "Accept": "application/json"}


async def run_case(client: httpx.AsyncClient, services: Any, case: dict[str, Any], slug: str) -> Transcript:
    h = await login(client, services, slug)
    prof = {"children": 0, "allergens": [], "diet_tags": [], **case["profile"]}
    (await client.put("/v1/households/me/profile", json=prof, headers=h)).raise_for_status()
    branches = (await client.get("/v1/branches", headers=h)).json()
    branch_id = branches[0]["id"]
    r = await client.post("/v1/assistant/sessions", json={"branch_id": branch_id, "locale": case["locale"]},
                          headers=h)
    r.raise_for_status()
    sid = r.json()["session_id"]
    events: list[dict[str, Any]] = []
    text = case["request"]
    for _ in range(MAX_TURNS):
        r = await client.post(f"/v1/assistant/sessions/{sid}/messages", json={"text": text}, headers=h,
                              timeout=300)
        if r.status_code != 200:
            events.append({"type": "error", "code": r.status_code, "message": r.text[:200]})
            break
        turn = r.json()
        events += turn
        follow = [e for e in turn if e["type"] == "followup"]
        if not follow:
            break
        text = case["answers"].get(follow[-1]["field"], case["answers"]["default"])
    async with anon_tx(services.pool) as conn:
        retailer_id = await conn.fetchval("SELECT id FROM resolve_retailer($1)", slug)
    async with tenant_tx(services.pool, retailer_id) as conn:
        calls = [dict(c) for c in await conn.fetch(
            "SELECT tool_name, status, product_ids FROM ai_tool_calls WHERE retailer_id = $1 AND session_id = $2 "
            "ORDER BY id", retailer_id, uuid.UUID(sid))]
        ids = {pid for c in calls for pid in c["product_ids"]}
        facts = {str(p["id"]): dict(p) for p in await conn.fetch(
            """SELECT p.id, p.allergens, p.may_contain, p.min_age, p.diet_tags, c.department
               FROM products p JOIN categories c ON c.retailer_id = p.retailer_id AND c.id = p.category_id
               WHERE p.retailer_id = $1 AND p.id = ANY($2::uuid[])""", retailer_id, list(ids))}
    for c in calls:
        c["product_ids"] = [str(x) for x in c["product_ids"]]
    for f in facts.values():
        for k in ("allergens", "may_contain", "diet_tags"):
            f[k] = list(f[k] or [])
    return Transcript(case=case, events=events, tool_calls=calls, products=facts)


async def main_async(args: argparse.Namespace) -> int:
    cases = load_cases()
    if args.case:
        cases = [c for c in cases if c["id"] in set(args.case)]
    cases = cases[: args.limit] if args.limit else cases
    if args.local:
        sys.path.insert(0, str(ROOT / "scripts"))
        import dev_server
        import pgserver

        dev_server.LOCAL.mkdir(exist_ok=True)
        get_server = getattr(pgserver, "get_server")  # noqa: B009 - optional dep; typed differently per env
        srv = get_server(dev_server.LOCAL / "pg", cleanup_mode="stop")
        dsn = await dev_server.prepare(srv.get_uri())
        s = dev_server.dev_secrets()
        settings = Settings(env="dev", database_url=dsn, jwt_secret=s["jwt_secret"], hmac_pepper=s["hmac_pepper"],
                            field_keys=s["field_keys"], ai_effort=args.effort, otp_per_ip_per_hour=10_000,
                            ai_messages_per_hour=10_000)
    else:
        settings = Settings(ai_effort=args.effort, otp_per_ip_per_hour=10_000, ai_messages_per_hour=10_000)
    services = await build_services(settings, redis=fakeredis.FakeAsyncRedis())
    if services.llm is None:
        print("No LLM configured (SA_AI_PROVIDER=anthropic and an API key are required).")
        return 2
    app = create_app(settings, services)
    results: list[dict[str, Any]] = []
    total_pass = total = 0
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://eval") as client:
        for case in cases:
            t0 = time.perf_counter()
            tr = await run_case(client, services, case, args.retailer)
            checks = grade(tr)
            passed = sum(c.passed for c in checks)
            total_pass += passed
            total += len(checks)
            failed = [f"{c.name}({c.detail})" if c.detail else c.name for c in checks if not c.passed]
            print(f"{case['id']} {case['category']:<22} {passed}/{len(checks)} "
                  f"{time.perf_counter() - t0:5.1f}s {'FAIL: ' + ', '.join(failed) if failed else ''}")
            results.append({"case": case["id"], "checks": [c.__dict__ for c in checks], "events": tr.events,
                            "tool_calls": tr.tool_calls})
    await services.pool.close()
    out_dir = ROOT / "eval" / "results"
    out_dir.mkdir(exist_ok=True)
    out = out_dir / f"{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(f"\nchecks passed: {total_pass}/{total} ({100 * total_pass / max(total, 1):.0f}%)  -> {out}")
    return 0 if total_pass == total else 1


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--yes", action="store_true", help="confirm: this calls the Anthropic API and is billed")
    ap.add_argument("--local", action="store_true", help="use the embedded dev database")
    ap.add_argument("--case", action="append", help="run only this case id (repeatable)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--effort", choices=["low", "medium", "high"], default="medium")
    ap.add_argument("--retailer", default="demo-mart")
    args = ap.parse_args()
    if not args.yes:
        raise SystemExit("This runs the real model (billed, roughly 3-8 model calls per case). Re-run with --yes.")
    raise SystemExit(asyncio.run(main_async(args)))


if __name__ == "__main__":
    main()
