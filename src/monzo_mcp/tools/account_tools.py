"""Account, balance, and pot tools."""

import time

import anyio

from .. import api
from ..db import get_db, save_balance
from ..errors import AccountNotFound, AmbiguousAccount
from ..helpers import (
    ACCOUNT_TYPES,
    AccountType,
    account_label,
    format_response,
    pence_to_pounds,
    require_auth,
)
from ..mcp_instance import mcp
from ..nicknames import load_nicknames, resolve_account_id

# Cache account list to avoid repeated /accounts API calls
_accounts_cache = None
_accounts_cache_time = 0
_ACCOUNTS_TTL = 300  # 5 minutes


def _get_accounts() -> list[dict]:
    """Fetch accounts, using a short-lived cache."""
    global _accounts_cache, _accounts_cache_time
    now = time.monotonic()
    if _accounts_cache is None or (now - _accounts_cache_time) > _ACCOUNTS_TTL:
        _accounts_cache = api.get("/accounts").get("accounts", [])
        _accounts_cache_time = now
    return _accounts_cache


def _resolve_account(
    account_type: str, account_id: str | None = None
) -> tuple[dict, str, str | None]:
    """Find the one open account a tool acts on.

    Returns (account, account_type, nickname), the nickname None when unset.
    `account_id` names it outright, by ID or by nickname, and `account_type`
    is then not consulted.
    Otherwise the type must name exactly one open account: a parent's login
    can list several children's accounts, and picking the first would answer
    for whichever child Monzo happens to list first.
    """
    nicknames = load_nicknames()
    account_id = resolve_account_id(account_id, nicknames)
    open_accounts = [
        (acct, ACCOUNT_TYPES[acct.get("type")])
        for acct in _get_accounts()
        if not acct.get("closed") and acct.get("type") in ACCOUNT_TYPES
    ]
    if account_id is not None:
        for acct, atype in open_accounts:
            if acct["id"] == account_id:
                return acct, atype, nicknames.get(acct["id"])
        raise AccountNotFound(f"No open account with ID {account_id!r} found")
    matches = [(acct, atype) for acct, atype in open_accounts if atype == account_type]
    if not matches:
        raise AccountNotFound(f"No open {account_type} account found")
    if len(matches) > 1:
        choices = "; ".join(
            f"{acct['id']} ({_describe(acct, nicknames.get(acct['id']))})" for acct, _ in matches
        )
        raise AmbiguousAccount(
            f"More than one open {account_type} account. Pass account_id, one of: {choices}"
        )
    acct, atype = matches[0]
    return acct, atype, nicknames.get(acct["id"])


def _describe(acct: dict, nickname: str | None) -> str:
    opened = f"opened {str(acct.get('created') or '?')[:10]}"
    return f"{nickname}, {opened}" if nickname else opened


def _named(result: dict, nickname: str | None) -> dict:
    """`result` with the account's nickname, when it has one."""
    if nickname:
        result["nickname"] = nickname
    return result


@mcp.tool(structured_output=False)
@require_auth
async def monzo_list_accounts() -> str:
    """List all Monzo accounts with their types, IDs and opening dates.

    Returns account details including whether each is personal, joint, flex
    (Monzo Flex) or kids (a child's account), and whether it is open or closed.
    Any other kind of account keeps Monzo's own type name (e.g. "uk_rewards")
    and is not synced. Monzo names the parent as the holder of a child's
    account and the child nowhere, so the ID and opening date tell children's
    accounts apart, and so does a `nickname`, present on any account given one
    in account_nicknames.json.
    """
    data = await anyio.to_thread.run_sync(_get_accounts)
    nicknames = load_nicknames()
    accounts = []
    for acct in data:
        accounts.append(
            _named(
                {
                    "id": acct["id"],
                    "type": ACCOUNT_TYPES.get(acct.get("type"), acct.get("type")),
                    "closed": acct.get("closed", False),
                    "created": acct.get("created"),
                },
                nicknames.get(acct["id"]),
            )
        )
    return format_response(accounts)


@mcp.tool(structured_output=False)
@require_auth
async def monzo_get_balance(
    account_type: AccountType = "personal", account_id: str | None = None
) -> str:
    """Get current balance for a Monzo account.

    Args:
        account_type: "personal", "joint", "flex" or "kids" (default: "personal")
        account_id: One account's ID, from monzo_list_accounts, or its nickname.
            Needed when the login holds more than one account of the type, such
            as two children's; account_type is then not consulted.

    Returns balance, spend today, and currency. Also records a balance snapshot.
    """

    def _fetch():
        acct, atype, nickname = _resolve_account(account_type, account_id)
        bal = api.get(f"/balance?account_id={acct['id']}")
        db = get_db()
        try:
            save_balance(
                db,
                atype,
                account_label(acct, atype),
                bal["balance"],
                bal.get("currency", "GBP"),
            )
        finally:
            db.close()
        return _named(
            {
                "account_type": atype,
                "account_id": acct["id"],
                "balance": pence_to_pounds(bal["balance"]),
                "total_balance": pence_to_pounds(bal.get("total_balance", bal["balance"])),
                "spend_today": pence_to_pounds(bal.get("spend_today", 0)),
                "currency": bal.get("currency", "GBP"),
            },
            nickname,
        )

    result = await anyio.to_thread.run_sync(_fetch)
    return format_response(result)


@mcp.tool(structured_output=False)
@require_auth
async def monzo_list_pots(
    account_type: AccountType = "personal", account_id: str | None = None
) -> str:
    """List all pots (savings buckets) for a Monzo account.

    Args:
        account_type: "personal", "joint", "flex" or "kids" (default: "personal")
        account_id: One account's ID, from monzo_list_accounts, or its nickname.
            Needed when the login holds more than one account of the type, such
            as two children's; account_type is then not consulted.

    Returns the account the pots belong to, plus pot names and balances.
    Also records balance snapshots.
    """

    def _fetch():
        acct, atype, nickname = _resolve_account(account_type, account_id)
        data = api.get(f"/pots?current_account_id={acct['id']}")
        db = get_db()
        try:
            pots = []
            for pot in data.get("pots", []):
                if pot.get("deleted"):
                    continue
                save_balance(db, atype, pot["name"], pot["balance"], pot.get("currency", "GBP"))
                entry = {
                    "id": pot["id"],
                    "name": pot["name"],
                    "balance": pence_to_pounds(pot["balance"]),
                    "currency": pot.get("currency", "GBP"),
                }
                if pot.get("goal_amount"):
                    entry["goal"] = pence_to_pounds(pot["goal_amount"])
                pots.append(entry)
        finally:
            db.close()
        # Naming the resolved account keeps an empty list from reading as
        # "no pots" when the caller meant a different account
        return _named({"account_type": atype, "account_id": acct["id"], "pots": pots}, nickname)

    result = await anyio.to_thread.run_sync(_fetch)
    return format_response(result)
