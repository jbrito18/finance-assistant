"""Standalone read-only Gmail search + body helper invoked inside the gmail-readonly-mcp venv.

Replaces the inline Python string previously embedded in ``telegram_bot.py``.
Expects one JSON argument describing ``queries``, ``aliases``, ``max_per_query``,
``max_full_bodies``, and ``max_body_chars``.
"""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any


async def run_search(plan: dict[str, Any]) -> dict[str, Any]:
    import httpx2 as httpx
    from gmail_mcp.accounts import AccountRegistry, client_secret_path
    from gmail_mcp.format import body_text, strip_quoted
    from gmail_mcp.gmail import GmailAPI
    from gmail_mcp.tokens import AccessTokens, ClientConfig, KeychainStore

    queries: list[str] = list(plan.get("queries") or [])
    wanted_aliases = {a.lower() for a in plan["aliases"]} if plan.get("aliases") else None
    max_n = int(plan.get("max_per_query", 25))
    max_full = int(plan.get("max_full_bodies", 15))
    max_body_chars = int(plan.get("max_body_chars", 1400))

    reg = AccountRegistry()
    all_accts = reg.all()
    if not all_accts:
        return {"accounts": [], "messages": []}
    selected = [a for a in all_accts if not wanted_aliases or a.alias.lower() in wanted_aliases]
    if not selected:
        selected = all_accts

    cfg = ClientConfig.load(client_secret_path())
    errors: list[str] = []
    ordered_hits: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()

    async with httpx.AsyncClient(timeout=25.0) as http:
        tokens = AccessTokens(cfg, KeychainStore(), http)
        api = GmailAPI(http, tokens)
        for acct in selected:
            for q_idx, query in enumerate(queries):
                try:
                    page = await api.search(acct.email, query, max_n)
                    for msg in page.messages:
                        mid = msg.get("id", "")
                        key = (acct.email, mid)
                        if not mid or key in seen_keys:
                            continue
                        seen_keys.add(key)
                        hdrs = {
                            h["name"].lower(): h["value"]
                            for h in msg.get("payload", {}).get("headers", [])
                        }
                        ordered_hits.append(
                            {
                                "account": acct.alias,
                                "email": acct.email,
                                "id": mid,
                                "matched_targeted": q_idx == 0 and len(queries) > 1,
                                "date": hdrs.get("date", ""),
                                "from": hdrs.get("from", ""),
                                "subject": hdrs.get("subject", "(no subject)"),
                                "snippet": (msg.get("snippet") or "")[:300],
                            }
                        )
                except Exception as exc:
                    errors.append(f"{acct.alias}: {exc}")

        to_fetch = ordered_hits[:max_full]

        async def _load_body(item: dict[str, Any]) -> None:
            try:
                full = await api.message(item["email"], item["id"])
                txt = strip_quoted(body_text(full.get("payload", {})))
                if txt:
                    item["body"] = txt[:max_body_chars]
            except Exception:
                pass

        if to_fetch:
            await asyncio.gather(*(_load_body(item) for item in to_fetch))

    for item in ordered_hits:
        item.pop("id", None)

    return {
        "connected_accounts": [{"alias": a.alias, "email": a.email} for a in all_accts],
        "searched_accounts": [{"alias": a.alias, "email": a.email} for a in selected],
        "queries_used": queries,
        "message_count": len(ordered_hits),
        "messages": ordered_hits[:45],
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    plan = json.loads(args[0]) if args else {}
    result = asyncio.run(run_search(plan))
    print(json.dumps(result))


if __name__ == "__main__":
    main()
