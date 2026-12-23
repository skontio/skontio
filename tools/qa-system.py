#!/usr/bin/env python3
"""Black-box attacks against a running demo instance (never against production: it creates and breaks data).

docker compose -p skontio-qa -f compose.dev.yaml up -d --build && ... exec skontio skontio demo
TOKEN=$(... exec skontio skontio mcp_token create demo --name qa --scope customers:read
        --scope recurring:read --scope recurring:write | grep ^skt_)
BASE=http://localhost:8098 TOKEN=$TOKEN uv run python tools/qa-system.py
"""

from __future__ import annotations

import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor

import httpx

BASE = os.environ.get("BASE", "http://localhost:8098")
TOKEN = os.environ["TOKEN"]
failures = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global failures
    failures += not ok
    print(f"{'OK  ' if ok else 'FUND'} {name}" + (f"  [{detail}]" if detail and not ok else ""))


def login() -> httpx.Client:
    client = httpx.Client(base_url=BASE, timeout=60, headers={"Origin": BASE})
    client.get("/auth/local/")
    client.post("/auth/local/", data={"username": "demo", "password": "demo", **csrf(client)})
    assert client.get("/zeiten/").status_code == 200, "login failed"
    return client


def csrf(client) -> dict:
    return {"csrfmiddlewaretoken": client.cookies.get("csrftoken", "")}


def post(client, url, **data):
    return client.post(url, data={**data, **csrf(client)})


def mcp(tool: str, arguments: dict) -> tuple[int, dict]:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
    headers = {"Authorization": f"Bearer {TOKEN}", "MCP-Protocol-Version": "2025-06-18",
               "Accept": "application/json, text/event-stream", "Content-Type": "application/json"}  # fmt: skip
    r = httpx.post(f"{BASE}/mcp", content=json.dumps(body), headers=headers, timeout=60)
    try:
        return r.status_code, r.json().get("result", r.json())
    except ValueError:
        return r.status_code, {}


def rows(page: str) -> int:
    return len(re.findall(r'name="eintrag"', page))


web = login()
overview = web.get("/zeiten/").text
customer = re.search(r'<option value="(\d+)"', overview).group(1)
url = f"/zeiten/kunde/{customer}/"
good = {"aktion": "buchen", "customer": customer, "started_at": "2026-03-02T09:00", "duration": "1"}
good["description"] = "qa"

print("--- access")
anon = httpx.Client(base_url=BASE)
check("anonymous cannot open time pages", anon.get("/zeiten/").status_code == 302)
check("POST without CSRF token is refused", web.post("/zeiten/", data=good).status_code == 403)
check("MCP without token is refused", anon.post("/mcp", json={}).status_code == 401)
check("MCP with a made-up token is refused",
      anon.post("/mcp", json={}, headers={"Authorization": "Bearer skt_nope"}).status_code == 401)  # fmt: skip

print("--- hostile input over HTTP (expect no 5xx)")
for label, data in {
    "customer id ²": {**good, "customer": "²"},
    "customer id 30 digits": {**good, "customer": "9" * 30},
    "NUL in description": {**good, "description": "a\x00b"},
    "NUL in tags": {**good, "tags": "a\x00b"},
    "2 MB description": {**good, "description": "x" * 2_000_000},
    "5000 digit duration": {**good, "duration": "9" * 5000},
}.items():
    status = post(web, "/zeiten/", **data).status_code
    check(f"booking: {label}", status < 500, f"HTTP {status}")
for label, value in {"²": "²", "30 digits": "9" * 30}.items():
    status = post(web, url, aktion="abrechnen", eintrag=value).status_code
    check(f"billing: entry id {label}", status < 500, f"HTTP {status}")
status = post(web, "/zeiten/", aktion="einstellungen", hourly_rate="99999999.99", rounding_minutes="15").status_code
check("largest hourly rate is accepted or refused cleanly", status < 500, f"HTTP {status}")
check("time pages still load afterwards", web.get("/zeiten/").status_code == 200 and web.get(url).status_code == 200)

print("--- races")
post(web, "/zeiten/", aktion="einstellungen", hourly_rate="80", rounding_minutes="15")
for _ in range(3):
    post(web, "/zeiten/", **{**good, "description": "race"})
ids = re.findall(r'name="eintrag" value="(\d+)"', web.get(url).text)
sessions = [login() for _ in range(8)]
with ThreadPoolExecutor(8) as pool:
    results = list(pool.map(lambda s: post(s, url, aktion="abrechnen", eintrag=ids), sessions))
drafts = {r.headers.get("location") for r in results if r.headers.get("location", "").startswith("/dokumente/")}
check("8 parallel billing clicks create exactly one draft", len(drafts) == 1, f"{len(drafts)} drafts")
check("parallel billing causes no 5xx", all(r.status_code < 500 for r in results))


def parallel(tool: str, args: dict) -> int:
    with ThreadPoolExecutor(12) as pool:
        out = list(pool.map(lambda _: mcp(tool, args), range(12)))
    return sum(1 for status, result in out if status == 200 and result and not result.get("isError"))


print("--- MCP")
status, result = mcp("recurring_invoice_list", {})
check("MCP list works", status == 200 and not result.get("isError"), str(result)[:200])
number = re.search(r"K-\d+", json.dumps(mcp("customer_search", {"query": "a"})[1]))
number = number.group(0) if number else "K-00001"
invoice = {"name": "QA Abo", "start_date": "2027-01-01", "customer_number": number,
           "lines": [{"text": "x", "unit": "HUR", "unit_price": "1", "quantity": "1"}]}  # fmt: skip
made = parallel("recurring_invoice_create", invoice)
check("12 parallel creates give one invoice series", made == 1, f"{made} created")
expense = {"name": "QA Server", "supplier": "h", "gross_amount": "1", "start_date": "2027-01-01"}
made = parallel("recurring_expense_create", expense)
check("12 parallel creates give one expense series", made == 1, f"{made} created")
for label, tool, args in (
    ("series id 10**30", "recurring_invoice_update", {"series_id": 10**30, "active": False}),
    ("NUL in name", "recurring_expense_create", {**expense, "name": "a\x00b"}),
    ("start 9999-12-31", "recurring_invoice_create", {**invoice, "name": "QA 9999", "start_date": "9999-12-31"}),
    ("expense start 9999", "recurring_expense_create", {**expense, "name": "QA 9999", "start_date": "9999-12-31"}),
):
    status, result = mcp(tool, args)
    check(f"MCP: {label} is handled", status < 500, f"HTTP {status}")

print("--- after the attacks")
for tool in ("recurring_invoice_list", "recurring_expense_list"):
    status, result = mcp(tool, {})
    check(f"{tool} still works", status == 200 and not result.get("isError"), f"HTTP {status} {str(result)[:150]}")
for page in ("/", "/wiederkehrend/", "/ausgaben/", "/zeiten/", "/dokumente/"):
    status = web.get(page).status_code
    check(f"page {page} still loads", status == 200, f"HTTP {status}")

print("--- poison (run last: it can break the pages for good)")
status = post(web, "/zeiten/", **{**good, "started_at": "0001-01-01T00:00"}).status_code
check("booking: year 0001", status < 500, f"HTTP {status}")
for page in ("/zeiten/", url):
    status = web.get(page).status_code
    check(f"page {page} survives a year 0001 entry", status == 200, f"HTTP {status}")

print(f"\n{failures} finding(s)")
sys.exit(1 if failures else 0)
