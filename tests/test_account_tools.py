"""Tests for the account and pot listing tools.

The Monzo API is stubbed, auth checks are satisfied with temp files, and
balance snapshots are captured instead of written.
"""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from monzo_mcp import helpers
from monzo_mcp.mcp_instance import mcp
from monzo_mcp.tools import account_tools

ACCOUNTS = [
    {"id": "acc_personal", "type": "uk_retail", "closed": False},
    {"id": "acc_joint", "type": "uk_retail_joint", "closed": False},
]

REWARDS = {"id": "acc_rewards", "type": "uk_rewards", "closed": False}

FLEX = {"id": "acc_flex", "type": "uk_monzo_flex", "closed": False}
# Monzo lists the parent as the holder of each child's account and names the
# child nowhere, so both carry the same owner.
PARENT = [{"user_id": "user_parent", "preferred_first_name": "Pat"}]
KID_A = {
    "id": "acc_kid_a",
    "type": "uk_retail_young",
    "closed": False,
    "created": "2024-08-01T10:00:00.000Z",
    "owners": PARENT,
}
KID_B = {
    "id": "acc_kid_b",
    "type": "uk_retail_young",
    "closed": False,
    "created": "2026-03-01T10:00:00.000Z",
    "owners": PARENT,
}

POTS = {
    "acc_flex": [],
    "acc_kid_a": [{"id": "pot_kid_a", "name": "Bike Fund", "balance": 2500}],
    "acc_kid_b": [{"id": "pot_kid_b", "name": "Holiday Money", "balance": 1000}],
    "acc_rewards": [{"id": "pot_wrong", "name": "Wrong Account", "balance": 100}],
    "acc_personal": [],
    "acc_joint": [
        {"id": "pot_bills", "name": "Bills", "balance": 694224, "currency": "GBP"},
        {"id": "pot_old", "name": "Retired", "balance": 0, "deleted": True},
        {"id": "pot_goal", "name": "Holiday", "balance": 5000, "goal_amount": 100000},
    ],
}


def _fake_get(path):
    if path == "/accounts":
        return {"accounts": ACCOUNTS}
    if path.startswith("/balance"):
        return {"balance": 1234, "currency": "GBP"}
    account_id = path.split("current_account_id=")[1]
    return {"pots": POTS[account_id]}


def _call(tool, saved=None, **kwargs):
    """Invoke a pot tool against the stubbed API and return parsed JSON."""
    # The tool caches /accounts across calls; each test starts from cold
    account_tools._accounts_cache = None
    with tempfile.NamedTemporaryFile() as f:
        fake_path = Path(f.name)
        with (
            patch.object(helpers, "MONZO_CLIENT_PATH", fake_path),
            patch.object(helpers, "MONZO_TOKENS_PATH", fake_path),
            patch.object(account_tools.api, "get", _fake_get),
            patch.object(account_tools, "get_db", lambda: _NullDB()),
            patch.object(
                account_tools,
                "save_balance",
                lambda db, atype, name, bal, cur: (saved if saved is not None else []).append(
                    (atype, name, bal)
                ),
            ),
        ):
            return json.loads(asyncio.run(tool(**kwargs)))


class _NullDB:
    def close(self):
        pass


class TestListPots(unittest.TestCase):
    def test_response_names_the_account_it_resolved(self):
        result = _call(account_tools.monzo_list_pots, account_type="joint")
        self.assertEqual(result["account_type"], "joint")
        self.assertEqual([p["name"] for p in result["pots"]], ["Bills", "Holiday"])

    def test_empty_result_still_names_the_account(self):
        # The failure this guards: a bare [] reads as "no pots anywhere" rather
        # than "no pots on the account that was actually resolved".
        result = _call(account_tools.monzo_list_pots, account_type="personal")
        self.assertEqual(
            result, {"account_type": "personal", "account_id": "acc_personal", "pots": []}
        )

    def test_deleted_pots_are_excluded(self):
        result = _call(account_tools.monzo_list_pots, account_type="joint")
        self.assertNotIn("Retired", [p["name"] for p in result["pots"]])

    def test_balances_are_pounds_and_goal_only_when_set(self):
        result = _call(account_tools.monzo_list_pots, account_type="joint")
        by_name = {p["name"]: p for p in result["pots"]}
        self.assertEqual(by_name["Bills"]["balance"], 6942.24)
        self.assertNotIn("goal", by_name["Bills"])
        self.assertEqual(by_name["Holiday"]["goal"], 1000.0)

    def test_snapshot_saved_for_each_listed_pot(self):
        saved = []
        _call(account_tools.monzo_list_pots, saved=saved, account_type="joint")
        self.assertEqual(saved, [("joint", "Bills", 694224), ("joint", "Holiday", 5000)])

    def test_invalid_account_type_is_rejected(self):
        """Through the server, because the constraint is in the schema.

        Called directly the tool reaches `_resolve_account_id` and fails for a
        different reason, which would pass while proving nothing.
        """
        schema = next(t for t in asyncio.run(mcp.list_tools()) if t.name == "monzo_list_pots")
        self.assertEqual(
            schema.input_schema["properties"]["account_type"]["enum"],
            ["personal", "joint", "flex", "kids"],
        )
        with self.assertRaises(Exception) as caught:
            asyncio.run(mcp.call_tool("monzo_list_pots", {"account_type": "savings"}))
        self.assertIn("savings", str(caught.exception))


class TestOtherAccountTypes(unittest.TestCase):
    """A login can hold accounts that are neither current nor joint, such as rewards."""

    def test_personal_never_resolves_to_another_account_type(self):
        with patch(f"{__name__}.ACCOUNTS", [REWARDS, *ACCOUNTS]):
            result = _call(account_tools.monzo_list_pots, account_type="personal")
        self.assertEqual(
            result, {"account_type": "personal", "account_id": "acc_personal", "pots": []}
        )

    def test_listing_names_another_type_as_monzo_does(self):
        with patch(f"{__name__}.ACCOUNTS", [REWARDS, *ACCOUNTS]):
            result = _call(account_tools.monzo_list_accounts)
        self.assertEqual(
            [(a["id"], a["type"]) for a in result],
            [("acc_rewards", "uk_rewards"), ("acc_personal", "personal"), ("acc_joint", "joint")],
        )


class TestFlexAndChildrenAccounts(unittest.TestCase):
    """A parent's login lists a Flex account and each child's account too."""

    def setUp(self):
        accounts = patch(f"{__name__}.ACCOUNTS", [*ACCOUNTS, FLEX, KID_A, KID_B])
        accounts.start()
        self.addCleanup(accounts.stop)

    def test_listing_names_flex_and_kids_with_their_opening_dates(self):
        result = _call(account_tools.monzo_list_accounts)
        by_id = {a["id"]: a for a in result}
        self.assertEqual(by_id["acc_flex"]["type"], "flex")
        self.assertEqual(
            [(by_id[i]["type"], by_id[i]["created"]) for i in ("acc_kid_a", "acc_kid_b")],
            [("kids", KID_A["created"]), ("kids", KID_B["created"])],
        )

    def test_the_one_flex_account_resolves_by_type(self):
        result = _call(account_tools.monzo_get_balance, account_type="flex")
        self.assertEqual((result["account_type"], result["account_id"]), ("flex", "acc_flex"))

    def test_a_type_with_two_accounts_is_refused_naming_both(self):
        """Answering for the first child Monzo lists would be a plausible wrong answer."""
        with self.assertRaises(Exception) as caught:
            _call(account_tools.monzo_list_pots, account_type="kids")
        said = str(caught.exception)
        # By ID and opening date: the holder is the same parent on both.
        for expected in (
            "account_id",
            "acc_kid_a (opened 2024-08-01)",
            "acc_kid_b (opened 2026-03-01)",
        ):
            self.assertIn(expected, said)
        self.assertNotIn("Pat", said)

    def test_an_account_id_picks_one_child(self):
        saved = []
        result = _call(account_tools.monzo_list_pots, saved=saved, account_id="acc_kid_b")
        self.assertEqual(result["account_id"], "acc_kid_b")
        self.assertEqual([p["name"] for p in result["pots"]], ["Holiday Money"])
        self.assertEqual(saved, [("kids", "Holiday Money", 1000)])

    def test_each_childs_balance_snapshot_carries_its_account_id(self):
        saved = []
        for account_id in ("acc_kid_a", "acc_kid_b"):
            _call(account_tools.monzo_get_balance, saved=saved, account_id=account_id)
        self.assertEqual(
            saved,
            [("kids", "Monzo Kids (acc_kid_a)", 1234), ("kids", "Monzo Kids (acc_kid_b)", 1234)],
        )

    def test_an_account_id_outside_the_synced_types_is_refused(self):
        with patch(f"{__name__}.ACCOUNTS", [REWARDS, *ACCOUNTS]):
            with self.assertRaises(Exception) as caught:
                _call(account_tools.monzo_get_balance, account_id="acc_rewards")
        self.assertIn("acc_rewards", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
