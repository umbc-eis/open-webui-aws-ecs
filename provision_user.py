"""Provision Open WebUI users and their LiteLLM per-person budget.

Every Open WebUI user chats through one shared LiteLLM key on the admin
connection. Open WebUI forwards the user's email in X-OpenWebUI-User-Email,
and LiteLLM maps that header to a *customer* whose budget caps the person.
So provisioning a user means two things:

  1. A LiteLLM customer whose id is the email, linked to a budget
     (default openwebui-default, $20/month). The link must be explicit:
     LiteLLM applies the key's default budget to unlinked customers only in
     memory, and its reset job skips them, so they would never reset.
  2. An Open WebUI account (skipped if one already exists, e.g. an SSO user
     who signed in first, or a user still pending approval).

No LiteLLM internal user or personal key is created any more; Direct
Connections were removed in Open WebUI v0.13.4.

The customer is created first, so the cap is in place before the first chat.
A customer row left behind by a failed Open WebUI step is harmless.

To give an existing user a different tier, create the budget in LiteLLM
(Access Control -> Budgets) and re-run with --budget-id; that relinks them.
To backfill users who already exist, see scripts/backfill-customers.py.
"""

import argparse
import json
import os
import secrets
import string
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_LITELLM_URL = "https://gateway.aws.genai.umbc.edu"
DEFAULT_OPENWEBUI_URL = "https://openwebui.aws.genai.umbc.edu"
DEFAULT_BUDGET_ID = "openwebui-default"
TIMEOUT = 30


class HTTPError(Exception):
    def __init__(self, method, url, status, body):
        super().__init__(f"{method} {url} -> HTTP {status}: {body[:300]}")
        self.status = status


def call(method, url, headers, body=None, params=None):
    """JSON request with the standard library, so no third-party install is needed."""
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=dict(headers))
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        raise HTTPError(method, url.split("?")[0], e.code, e.read().decode(errors="replace")) from None


class Provisioner:
    def __init__(self, litellm_url, openwebui_url, litellm_key, openwebui_token):
        self.litellm_url = litellm_url.rstrip("/")
        self.openwebui_url = openwebui_url.rstrip("/")
        self.ll = {"Authorization": f"Bearer {litellm_key}"}
        self.ow = {"Authorization": f"Bearer {openwebui_token}"}
        self._ow_users = None

    # --- LiteLLM -------------------------------------------------------------

    def check_budget(self, budget_id):
        """Exit early if the budget is missing, rather than failing per user."""
        budgets = call("POST", f"{self.litellm_url}/budget/info", self.ll, {"budgets": [budget_id]})
        if not budgets:
            sys.exit(f"Error: budget '{budget_id}' does not exist in LiteLLM.")
        b = budgets[0]
        print(f"[LiteLLM] Budget {b['budget_id']}: ${b['max_budget']} per {b['budget_duration']}")

    def get_customer(self, email):
        try:
            return call("GET", f"{self.litellm_url}/customer/info", self.ll, params={"end_user_id": email})
        except HTTPError as e:
            if e.status == 404:
                return None
            raise

    def ensure_customer(self, email, budget_id, budget_explicit):
        """Create the customer, or link an existing one, to budget_id.

        An existing customer on a different budget is an exception someone set on
        purpose, so it is only relinked when --budget-id was passed explicitly.
        """
        customer = self.get_customer(email)
        payload = {"user_id": email, "budget_id": budget_id}

        if customer is None:
            op = "new"
        elif customer.get("budget_id") == budget_id:
            print(f"[LiteLLM] Customer '{email}' already on {budget_id}")
            return
        elif customer.get("budget_id") is None or budget_explicit:
            op = "update"
        else:
            print(
                f"[LiteLLM] Customer '{email}' is on '{customer['budget_id']}'; leaving it "
                f"(pass --budget-id {budget_id} to relink)"
            )
            return

        call("POST", f"{self.litellm_url}/customer/{op}", self.ll, payload)
        verb = "Created" if op == "new" else f"Linked existing (was {customer.get('budget_id')})"
        print(f"[LiteLLM] {verb} customer '{email}' on {budget_id}")

    # --- Open WebUI ----------------------------------------------------------

    def find_openwebui_user(self, email):
        # Fetched once per run; /users/all returns every account in one response.
        if self._ow_users is None:
            users = call("GET", f"{self.openwebui_url}/api/v1/users/all", self.ow)["users"]
            self._ow_users = {u["email"].lower(): u for u in users if u.get("email")}
        return self._ow_users.get(email.lower())

    def create_openwebui_user(self, email, is_admin):
        # A random password the user never sees: they sign in with SSO, which
        # merges into this account by email (OAUTH_MERGE_ACCOUNTS_BY_EMAIL).
        alphabet = string.ascii_letters + string.digits + string.punctuation
        password = "".join(secrets.choice(alphabet) for _ in range(48))
        role = "admin" if is_admin else "user"
        call(
            "POST",
            f"{self.openwebui_url}/api/v1/auths/add",
            self.ow,
            {"email": email, "password": password, "name": email, "role": role},
        )
        self._ow_users[email.lower()] = {"email": email, "role": role}
        print(f"[Open WebUI] Created '{email}' with role {role}")

    # --- Orchestration -------------------------------------------------------

    def process(self, email, budget_id, budget_explicit, is_admin):
        print(f"\n--- {email} ---")
        try:
            existing = self.find_openwebui_user(email)
            # Customer ids must match the email exactly as Open WebUI stores and
            # forwards it, so reuse the stored form for an existing account.
            if existing:
                email = existing["email"]

            self.ensure_customer(email, budget_id, budget_explicit)

            if existing:
                print(f"[Open WebUI] '{email}' already exists (role {existing['role']}); not changed")
                if existing["role"] == "pending":
                    print("[Open WebUI] Still pending: approve them in Admin Panel -> Users")
            else:
                self.create_openwebui_user(email, is_admin)
            return True
        except (HTTPError, urllib.error.URLError, OSError) as e:
            print(f"!!! Failed for {email}: {e}", file=sys.stderr)
            return False


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""examples:
  python provision_user.py -u someone@umbc.edu
  python provision_user.py -f users.txt
  python provision_user.py -u admin@umbc.edu --admin
  python provision_user.py -u poweruser@umbc.edu --budget-id openwebui-power-user

environment: LITELLM_ADMIN_KEY, OPENWEBUI_ADMIN_TOKEN (the Open WebUI API key
from Account Settings, not the JWT); LITELLM_URL / OPENWEBUI_URL optional.""",
    )
    who = parser.add_mutually_exclusive_group(required=True)
    who.add_argument("-u", "--username", help="a single email to provision")
    who.add_argument("-f", "--file", help="a file of emails, one per line")
    parser.add_argument(
        "--budget-id",
        help=f"LiteLLM budget to link (default {DEFAULT_BUDGET_ID}); passing it relinks users on another budget",
    )
    parser.add_argument("-a", "--admin", action="store_true", help="create new Open WebUI accounts as admin")
    parser.add_argument("--litellm-url", default=os.getenv("LITELLM_URL", DEFAULT_LITELLM_URL))
    parser.add_argument("--openwebui-url", default=os.getenv("OPENWEBUI_URL", DEFAULT_OPENWEBUI_URL))
    args = parser.parse_args()

    litellm_key = os.getenv("LITELLM_ADMIN_KEY")
    openwebui_token = os.getenv("OPENWEBUI_ADMIN_TOKEN")
    if not litellm_key or not openwebui_token:
        sys.exit("Error: LITELLM_ADMIN_KEY and OPENWEBUI_ADMIN_TOKEN must be set.")

    if args.username:
        emails = [args.username.strip()]
    else:
        try:
            with open(args.file) as f:
                emails = [line.strip() for line in f if line.strip() and not line.startswith("#")]
        except OSError as e:
            sys.exit(f"Error reading {args.file}: {e}")

    budget_id = args.budget_id or DEFAULT_BUDGET_ID
    p = Provisioner(args.litellm_url, args.openwebui_url, litellm_key, openwebui_token)
    p.check_budget(budget_id)

    failed = []
    for email in emails:
        if not p.process(email, budget_id, args.budget_id is not None, args.admin):
            failed.append(email)
        time.sleep(0.1)

    print(f"\nDone: {len(emails) - len(failed)} ok, {len(failed)} failed.")
    if failed:
        print("Failed: " + ", ".join(failed), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
