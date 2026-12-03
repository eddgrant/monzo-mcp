"""Spending analysis tools."""

from datetime import date, timedelta

import anyio

from ..db import get_db
from ..helpers import (
    SPENDING_ACCOUNT_TYPES,
    AccountType,
    format_response,
    parse_month,
    pence_to_pounds,
    require_auth,
)
from ..mcp_instance import mcp
from ..nicknames import resolve_account_id
from .transaction_tools import auto_sync_if_stale, no_transactions_error


def _account_conditions(account_type, account_id):
    """The account half of a spending query's WHERE clause, and its parameters.

    Unasked, only the accounts in SPENDING_ACCOUNT_TYPES are counted: the money
    in a Flex or a child's account left the current account first, as a debit
    already counted there.
    """
    conditions, params = [], []
    if account_type:
        conditions.append("account_type = ?")
        params.append(account_type)
    if account_id:
        conditions.append("account_id = ?")
        params.append(account_id)
    if not conditions:
        conditions.append(f"account_type IN ({', '.join('?' * len(SPENDING_ACCOUNT_TYPES))})")
        params.extend(SPENDING_ACCOUNT_TYPES)
    return conditions, params


@mcp.tool(structured_output=False)
@require_auth
async def monzo_spending(
    month: str | None = None,
    category: str | None = None,
    account_type: AccountType | None = None,
    detail: bool = False,
    account_id: str | None = None,
) -> str:
    """Analyse spending from cached Monzo transactions.

    Auto-syncs if the cache is stale (last sync before today).

    Every result carries `account_type` and `account_id`, echoing the filters
    applied and null when unfiltered, so a zero total says which account it
    measured. Unfiltered, it counts the personal and joint accounts only: a Flex
    repayment and a child's top-up are already debits there, so adding the Flex
    purchase or the child's spending would count the same money twice. Ask for
    "flex" or "kids", or one account by ID, to see that spending on its own.

    Args:
        month: Month in YYYY-MM format (default: current month)
        category: Filter by category, e.g. "groceries", "eating_out", "transport"
        account_type: "personal", "joint", "flex" or "kids" (default: personal
            and joint)
        detail: If true, return individual transactions instead of category summary
        account_id: One account's ID, from monzo_list_accounts, or its
            nickname, such as one child's account
    """
    if month is not None:
        month = parse_month(month)
    account_id = resolve_account_id(account_id)

    def _analyse():
        auto_sync_if_stale()
        db = get_db()
        try:
            count = db.execute("SELECT COUNT(*) FROM monzo_transactions").fetchone()[0]
            if count == 0:
                return format_response(no_transactions_error(db))

            target_month = month or date.today().strftime("%Y-%m")

            conditions = ["amount < 0", "created LIKE ?"]
            params = [f"{target_month}%"]

            if category:
                conditions.append("category = ?")
                params.append(category)
            account_conditions, account_params = _account_conditions(account_type, account_id)
            conditions += account_conditions
            params += account_params

            where = " AND ".join(conditions)

            if detail:
                rows = db.execute(
                    f"""SELECT created, amount, description, merchant_name, category, account_type
                        FROM monzo_transactions WHERE {where}
                        ORDER BY created ASC, amount ASC""",
                    params,
                ).fetchall()

                if not rows:
                    return format_response(
                        {
                            "month": target_month,
                            "account_type": account_type,
                            "account_id": account_id,
                            "transactions": [],
                            "total": 0,
                        }
                    )

                transactions = []
                total = 0
                for r in rows:
                    amt = pence_to_pounds(r["amount"])
                    total += amt
                    transactions.append(
                        {
                            "date": r["created"][:10],
                            "amount": amt,
                            "description": r["description"],
                            "merchant": r["merchant_name"],
                            "category": r["category"],
                            "account_type": r["account_type"],
                        }
                    )

                return format_response(
                    {
                        "month": target_month,
                        "account_type": account_type,
                        "account_id": account_id,
                        "transactions": transactions,
                        "count": len(transactions),
                        "total": round(total, 2),
                    }
                )

            rows = db.execute(
                f"""SELECT category, COUNT(*) as cnt, SUM(amount) as total
                    FROM monzo_transactions WHERE {where}
                    GROUP BY category ORDER BY total ASC""",
                params,
            ).fetchall()

            if not rows:
                return format_response(
                    {
                        "month": target_month,
                        "account_type": account_type,
                        "account_id": account_id,
                        "categories": [],
                        "grand_total": 0,
                    }
                )

            categories = []
            grand_total = 0
            for row in rows:
                total = abs(pence_to_pounds(row["total"]))
                grand_total += total
                categories.append(
                    {
                        "category": row["category"] or "(uncategorised)",
                        "count": row["cnt"],
                        "total": round(total, 2),
                    }
                )

            merchants = db.execute(
                f"""SELECT merchant_name, COUNT(*) as cnt, SUM(amount) as total
                    FROM monzo_transactions WHERE {where} AND merchant_name IS NOT NULL
                    GROUP BY merchant_name ORDER BY total ASC LIMIT 15""",
                params,
            ).fetchall()

            top_merchants = []
            for m in merchants:
                top_merchants.append(
                    {
                        "merchant": m["merchant_name"],
                        "count": m["cnt"],
                        "total": round(abs(pence_to_pounds(m["total"])), 2),
                    }
                )

            result = {
                "month": target_month,
                "account_type": account_type,
                "account_id": account_id,
                "categories": categories,
                "grand_total": round(grand_total, 2),
                "top_merchants": top_merchants,
            }

            if not month:
                prev_month = (date.today().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
                # The same category and account filters as the month above it.
                # Comparing a filtered month against an unfiltered one reports
                # the difference between two different questions as a change.
                prev_conditions = ["amount < 0", "created LIKE ?"]
                prev_params = [f"{prev_month}%"]
                if category:
                    prev_conditions.append("category = ?")
                    prev_params.append(category)
                prev_conditions += account_conditions
                prev_params += account_params

                prev_total_row = db.execute(
                    "SELECT SUM(amount) FROM monzo_transactions "
                    f"WHERE {' AND '.join(prev_conditions)}",
                    prev_params,
                ).fetchone()[0]

                if prev_total_row:
                    prev = abs(pence_to_pounds(prev_total_row))
                    diff = grand_total - prev
                    pct = (diff / prev * 100) if prev else 0
                    result["vs_previous"] = {
                        "previous_month": prev_month,
                        "previous_total": round(prev, 2),
                        "change": round(diff, 2),
                        "change_pct": round(pct, 1),
                    }

            return format_response(result)
        finally:
            db.close()

    return await anyio.to_thread.run_sync(_analyse)
