"""
title: My AI Budget
author: open-webui-aws-fargate
version: 2.0.0
description: Shows the signed-in user's LiteLLM spend against their monthly budget, what is left, and when it resets.
required_open_webui_version: 0.9.0
"""

# How this works
# --------------
# Open WebUI forwards each user's email to LiteLLM (X-OpenWebUI-User-Email),
# and LiteLLM tracks that email as a *customer* with its own budget. This tool
# looks up the calling user's customer record with GET /customer/info.
#
# The email comes from __user__, never from the model or the user, so nobody
# can look up someone else's budget by asking for it.
#
# Admin setup (Valves): litellm_api_key must be able to call /customer/info.
# That route is admin-viewer level. Use a dedicated key owned by a LiteLLM user
# with role proxy_admin_viewer and allowed_routes ["/customer/info"], not a
# full admin key: the key sits in this tool's valves, which every Open WebUI
# admin can read.

import re
from datetime import datetime, timedelta, timezone
from typing import Optional

import aiohttp
from pydantic import BaseModel, Field


class Tools:
    class Valves(BaseModel):
        litellm_proxy_url: str = Field(
            default="https://gateway.aws.genai.umbc.edu",
            description="Base URL of the LiteLLM proxy (no trailing slash).",
        )
        litellm_api_key: str = Field(
            default="",
            description="Read-only key that can call /customer/info (proxy_admin_viewer, allowed_routes ['/customer/info']).",
        )
        timeout_seconds: int = Field(default=10, description="HTTP timeout for the LiteLLM call.")

    def __init__(self):
        self.valves = self.Valves()
        self.citation = False

    async def get_my_budget(self, __user__: Optional[dict] = None, __event_emitter__=None) -> str:
        """
        Show the user's AI usage budget: how much they have spent this period, their
        limit, how much is left, their spend rate, and when the budget resets.

        Call this when the user asks about their budget, spend, remaining balance,
        usage limit, cost, reset date, or whether they are close to their limit.
        """

        async def status(text: str, done: bool) -> None:
            if __event_emitter__:
                await __event_emitter__({"type": "status", "data": {"description": text, "done": done}})

        email = (__user__ or {}).get("email")
        if not email:
            return "**Budget check failed:** could not tell which user is signed in."
        if not self.valves.litellm_api_key:
            return "**Budget check is not set up yet.** Ask an administrator to configure this tool's LiteLLM key."

        await status("Checking your budget...", False)
        url = f"{self.valves.litellm_proxy_url.rstrip('/')}/customer/info"
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    url,
                    params={"end_user_id": email},
                    headers={"Authorization": f"Bearer {self.valves.litellm_api_key}"},
                    timeout=aiohttp.ClientTimeout(total=self.valves.timeout_seconds),
                ) as resp:
                    if resp.status == 404:
                        await status("No usage yet.", True)
                        return (
                            f"## My AI Budget\n\nNo usage is recorded for **{email}** yet. "
                            "Your budget starts tracking with your first chat. If this still shows "
                            "after you have used the assistant, ask an administrator to check your account."
                        )
                    if resp.status in (401, 403):
                        await status("Budget lookup not permitted.", True)
                        return "**Budget check failed:** the tool's LiteLLM key was rejected. Ask an administrator to check it."
                    if resp.status != 200:
                        await status(f"Error {resp.status}", True)
                        return f"**Budget check failed:** LiteLLM returned HTTP {resp.status}. Please try again later."
                    data = await resp.json()
        except (aiohttp.ClientError, TimeoutError) as e:
            await status("Could not reach the budget service.", True)
            return f"**Budget check failed:** could not reach the budget service ({type(e).__name__}). Please try again later."

        await status("Done.", True)
        return _format(email, data)


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------


def _usd(value: Optional[float]) -> str:
    if value is None:
        return "not set"
    # Small balances need the cents visible; tiny test spend needs more.
    return f"${value:,.2f}" if abs(value) >= 0.01 or value == 0 else f"${value:,.4f}"


def _parse_time(iso: Optional[str]) -> Optional[datetime]:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None


def _countdown(dt: datetime) -> str:
    delta = dt - datetime.now(timezone.utc)
    if delta.total_seconds() <= 0:
        return "due now"
    days, rem = delta.days, delta.seconds
    hours, minutes = rem // 3600, (rem % 3600) // 60
    parts = [f"{days}d"] if days else []
    if hours:
        parts.append(f"{hours}h")
    if not days and minutes:
        parts.append(f"{minutes}m")
    return "in " + (" ".join(parts) or "<1m")


def _period(duration: Optional[str]) -> Optional[timedelta]:
    """LiteLLM durations such as 30d, 24h, 1mo. Months are approximated as 30 days."""
    match = re.fullmatch(r"(\d+)\s*(mo|d|h|m|s)", (duration or "").strip())
    if not match:
        return None
    n, unit = int(match.group(1)), match.group(2)
    return {
        "mo": timedelta(days=30 * n),
        "d": timedelta(days=n),
        "h": timedelta(hours=n),
        "m": timedelta(minutes=n),
        "s": timedelta(seconds=n),
    }[unit]


def _describe_period(duration: Optional[str]) -> str:
    return {"1mo": "month", "30d": "month", "1d": "day", "24h": "day", "7d": "week"}.get(
        (duration or "").strip(), duration or "period"
    )


def _bar(pct: float, width: int = 20) -> str:
    filled = max(0, min(width, round(pct / 100 * width)))
    return "█" * filled + "░" * (width - filled)


def _format(email: str, data: dict) -> str:
    spend = float(data.get("spend") or 0)
    budget = data.get("litellm_budget_table") or {}
    max_budget = budget.get("max_budget")
    duration = budget.get("budget_duration")
    reset_at = _parse_time(budget.get("budget_reset_at"))
    per = _describe_period(duration)

    lines = ["## My AI Budget\n"]

    if data.get("blocked"):
        lines.append("> **Your access is currently blocked.** Ask an administrator for help.\n")

    if max_budget is None:
        lines.append(f"**Spent so far:** {_usd(spend)}\n")
        lines.append("No budget is linked to your account yet. Ask an administrator to check your account.")
        return "\n".join(lines)

    remaining = max(0.0, max_budget - spend)
    pct = (spend / max_budget * 100) if max_budget > 0 else 100.0

    lines.append(f"`{_bar(pct)}` **{pct:.1f}% used**\n")
    lines.append("| | |")
    lines.append("|---|---|")
    lines.append(f"| **Spent this {per}** | {_usd(spend)} |")
    lines.append(f"| **Budget** | {_usd(max_budget)} per {per} |")
    lines.append(f"| **Remaining** | {_usd(remaining)} |")
    if reset_at:
        lines.append(f"| **Resets** | {reset_at.strftime('%b %d, %Y %H:%M UTC')} ({_countdown(reset_at)}) |")

    # Spend rate since the period began. The first period began when the budget
    # was created, not a full period before the reset, so don't dilute it.
    period = _period(duration)
    run_out: Optional[datetime] = None
    if reset_at and period and 0 < spend < max_budget:
        now = datetime.now(timezone.utc)
        start = reset_at - period
        created = _parse_time(budget.get("created_at"))
        if created and created > start:
            start = created
        elapsed = (now - start).total_seconds()
        if elapsed > 3600 and reset_at > now:
            rate = spend / elapsed
            lines.append(f"| **Average spend** | about {_usd(rate * 86400)} per day |")
            eta = now + timedelta(seconds=remaining / rate)
            if eta < reset_at:
                run_out = eta
                lines.append(f"| **At this rate** | runs out around {eta.strftime('%b %d')}, before the reset |")
            else:
                lines.append("| **At this rate** | lasts until the reset |")

    if spend >= max_budget:
        when = f" It resets {_countdown(reset_at)}." if reset_at else ""
        lines.append(f"\n**You have reached your budget**, so new requests will be refused until it resets.{when}")
    elif pct >= 80 or run_out:
        lines.append(f"\n**Heads up:** you have used {pct:.0f}% of this {per}'s budget.")

    lines.append(
        "\n_Spend can take about a minute to appear after a chat. Background features such as chat titles "
        "and document search also count, but they cost a tiny fraction of a cent._"
    )
    return "\n".join(lines)
