#!/usr/bin/env python3
"""Link every Open WebUI user to the LiteLLM per-person budget.

Open WebUI sends each user's email in X-OpenWebUI-User-Email on admin-connection
requests, and LiteLLM maps that header to a *customer* (general_settings.
user_header_mappings). The shared Open WebUI key has a Default Customer Budget,
but LiteLLM applies that default only in memory: a customer created implicitly
keeps budget_id = null, and the budget reset job never resets those rows. So a
user who relies on the default is capped once and stays capped. This script
gives each Open WebUI user an explicit customer row linked to the budget.

The source of truth is Open WebUI's user list. LiteLLM internal users that have
no Open WebUI account are not touched, and neither are LiteLLM's other
customers (for example Claude Code session ids sent in the `user` field).

For each Open WebUI user (roles `user` and `admin`; `pending` with
--include-pending), keyed by the email exactly as Open WebUI stores it:

  no customer row             -> /customer/new    with budget_id
  row with budget_id = null   -> /customer/update with budget_id (spend kept)
  row already on the budget   -> left alone
  row on a different budget   -> left alone and reported, so per-person
                                 exceptions survive (use --force to relink)

Dry run by default; pass --apply to write.

Environment: LITELLM_ADMIN_KEY, OPENWEBUI_ADMIN_TOKEN (both admin), and
optionally LITELLM_URL / OPENWEBUI_URL.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from collections import Counter

DEFAULT_LITELLM_URL = "https://gateway.aws.genai.umbc.edu"
DEFAULT_OPENWEBUI_URL = "https://openwebui.aws.genai.umbc.edu"
DEFAULT_BUDGET_ID = "openwebui-default"
ACTIVE_ROLES = {"user", "admin"}


def call(method: str, url: str, token: str, body: dict | None = None) -> object:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        raise RuntimeError(f"{method} {url} -> HTTP {e.code}: {detail}") from None


CUSTOMER_PAGE_SIZE = 100  # the most /customer/list accepts


def list_customers(litellm: str, token: str) -> dict[str, dict]:
    """Every LiteLLM customer, keyed by user_id.

    Since LiteLLM v1.108.29, /customer/list returns one page (50 rows by default,
    at most 100), ordered by user_id. The response is still a bare array with no
    next-page marker, so keep asking until a page comes back short. A single call
    would miss everyone after the first page and plan them all as "create".

    Older proxies ignore page/page_size and return everything each time. Stopping
    when a page adds no new ids keeps that from looping forever.
    """
    customers: dict[str, dict] = {}
    page = 1
    while True:
        rows = call("GET", f"{litellm}/customer/list?page={page}&page_size={CUSTOMER_PAGE_SIZE}", token)
        new = {c["user_id"]: c for c in rows if c["user_id"] not in customers}
        customers.update(new)
        if len(rows) < CUSTOMER_PAGE_SIZE or not new:
            return customers
        page += 1


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
    p.add_argument("--budget-id", default=DEFAULT_BUDGET_ID, help=f"budget to link (default: {DEFAULT_BUDGET_ID})")
    p.add_argument("--include-pending", action="store_true", help="also link users still pending approval")
    p.add_argument("--force", action="store_true", help="relink customers that are on a different budget")
    p.add_argument("--only", metavar="EMAIL", action="append", help="limit to these emails (repeatable)")
    args = p.parse_args()

    litellm = os.getenv("LITELLM_URL", DEFAULT_LITELLM_URL).rstrip("/")
    openwebui = os.getenv("OPENWEBUI_URL", DEFAULT_OPENWEBUI_URL).rstrip("/")
    ll_key = os.getenv("LITELLM_ADMIN_KEY")
    ow_token = os.getenv("OPENWEBUI_ADMIN_TOKEN")
    if not ll_key or not ow_token:
        sys.exit("LITELLM_ADMIN_KEY and OPENWEBUI_ADMIN_TOKEN must be set")

    # The budget must exist, or every write below would fail one by one.
    budgets = call("POST", f"{litellm}/budget/info", ll_key, {"budgets": [args.budget_id]})
    if not budgets:
        sys.exit(f"budget {args.budget_id!r} not found in LiteLLM")
    b = budgets[0]
    print(f"Budget {b['budget_id']}: ${b['max_budget']} per {b['budget_duration']}, next reset {b['budget_reset_at']}")

    roles = ACTIVE_ROLES | ({"pending"} if args.include_pending else set())
    ow_users = call("GET", f"{openwebui}/api/v1/users/all", ow_token)["users"]
    skipped_roles = Counter(u["role"] for u in ow_users if u["role"] not in roles)
    emails = sorted({u["email"] for u in ow_users if u["role"] in roles and u.get("email")})
    if args.only:
        wanted = set(args.only)
        missing = wanted - set(emails)
        if missing:
            print(f"Not active Open WebUI users, ignored: {', '.join(sorted(missing))}")
        emails = [e for e in emails if e in wanted]
    print(f"Open WebUI users in scope: {len(emails)} (skipped by role: {dict(skipped_roles) or 'none'})")

    customers = list_customers(litellm, ll_key)
    print(f"LiteLLM customers: {len(customers)}")

    plan: dict[str, list[str]] = {"create": [], "link": [], "relink": [], "ok": [], "other_budget": []}
    for email in emails:
        c = customers.get(email)
        if c is None:
            plan["create"].append(email)
        elif c.get("budget_id") is None:
            plan["link"].append(email)
        elif c["budget_id"] == args.budget_id:
            plan["ok"].append(email)
        elif args.force:
            plan["relink"].append(email)
        else:
            plan["other_budget"].append(email)

    print(
        f"\ncreate {len(plan['create'])}, link existing {len(plan['link'])}, "
        f"relink {len(plan['relink'])}, already linked {len(plan['ok'])}, "
        f"left on another budget {len(plan['other_budget'])}"
    )
    for email in plan["link"]:
        print(f"  link    {email} (spend so far ${customers[email].get('spend') or 0:.6f})")
    for email in plan["relink"]:
        print(f"  relink  {email} (was {customers[email]['budget_id']})")
    for email in plan["other_budget"]:
        print(f"  keep    {email} on {customers[email]['budget_id']}")

    if not args.apply:
        print("\nDry run; nothing written. Re-run with --apply to make these changes.")
        return 0

    failures = 0
    writes = [("new", e) for e in plan["create"]] + [("update", e) for e in plan["link"] + plan["relink"]]
    for i, (op, email) in enumerate(writes, 1):
        try:
            call("POST", f"{litellm}/customer/{op}", ll_key, {"user_id": email, "budget_id": args.budget_id})
        except RuntimeError as e:
            failures += 1
            print(f"  FAILED {email}: {e}", file=sys.stderr)
        if i % 50 == 0:
            print(f"  ... {i}/{len(writes)}")

    print(f"\nDone: {len(writes) - failures} written, {failures} failed.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
