"""Tests for account nicknames, kept in account_nicknames.json.

Monzo lists a parent as the holder of each child's account and names the
child nowhere, so a nickname is the only name such an account has. The
conftest fixture points the file at a temp directory; these tests write it.
"""

import json
import unittest
from unittest.mock import patch

import pytest

from monzo_mcp import nicknames
from monzo_mcp.errors import AmbiguousNickname
from monzo_mcp.tools import account_tools, transaction_tools
from tests.test_account_tools import ACCOUNTS, KID_A, KID_B, _call
from tests.test_read_tools import _call as _read_call
from tests.test_read_tools import _make_db
from tests.test_spending_tool import LINKED_ACCOUNT_TXNS, make_db, run_spending


@pytest.fixture(autouse=True)
def _write(request):
    """Give each test a `write` helper for the isolated nicknames file."""

    def write(content):
        path = nicknames.ACCOUNT_NICKNAMES_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if isinstance(content, str) else json.dumps(content))

    if request.instance is not None:
        request.instance.write = write


NAMES = {"acc_kid_a": "Alex", "acc_kid_b": "Sam"}


class TestLoading(unittest.TestCase):
    def test_no_file_means_no_nicknames(self):
        self.assertEqual(nicknames.load_nicknames(), {})

    def test_an_unreadable_file_means_no_nicknames(self):
        for content in ("{not json", "[]", '"Alex"'):
            with self.subTest(content=content):
                self.write(content)
                self.assertEqual(nicknames.load_nicknames(), {})

    def test_only_non_empty_string_names_are_kept(self):
        self.write({"acc_a": " Alex ", "acc_b": "", "acc_c": 3, "acc_d": None})
        self.assertEqual(nicknames.load_nicknames(), {"acc_a": "Alex"})


class TestResolving(unittest.TestCase):
    def test_a_nickname_resolves_whatever_its_case(self):
        self.assertEqual(nicknames.resolve_account_id("sAm", NAMES), "acc_kid_b")

    def test_an_id_passes_through(self):
        self.assertEqual(nicknames.resolve_account_id("acc_kid_a", NAMES), "acc_kid_a")
        self.assertEqual(nicknames.resolve_account_id("acc_other", NAMES), "acc_other")

    def test_an_id_wins_over_a_nickname_spelling_it(self):
        names = {"acc_kid_a": "acc_kid_b", "acc_kid_b": "Sam"}
        self.assertEqual(nicknames.resolve_account_id("acc_kid_b", names), "acc_kid_b")

    def test_a_shared_nickname_is_refused_naming_both(self):
        with self.assertRaises(AmbiguousNickname) as caught:
            nicknames.resolve_account_id("alex", {"acc_1": "Alex", "acc_2": "alex"})
        self.assertIn("acc_1", str(caught.exception))
        self.assertIn("acc_2", str(caught.exception))


class TestAccountTools(unittest.TestCase):
    def setUp(self):
        self.write(NAMES)
        self.accounts = [*ACCOUNTS, KID_A, KID_B]

    def _call(self, tool, **kwargs):
        with patch("tests.test_account_tools.ACCOUNTS", self.accounts):
            return _call(tool, **kwargs)

    def test_listing_shows_nicknames_only_where_given(self):
        result = self._call(account_tools.monzo_list_accounts)
        self.assertEqual(
            {a["id"]: a.get("nickname") for a in result},
            {"acc_personal": None, "acc_joint": None, "acc_kid_a": "Alex", "acc_kid_b": "Sam"},
        )

    def test_a_nickname_picks_the_account(self):
        result = self._call(account_tools.monzo_get_balance, account_id="Sam")
        self.assertEqual((result["account_id"], result["nickname"]), ("acc_kid_b", "Sam"))

    def test_the_ambiguity_refusal_names_each_child(self):
        with self.assertRaises(Exception) as caught:
            self._call(account_tools.monzo_list_pots, account_type="kids")
        said = str(caught.exception)
        self.assertIn("acc_kid_a (Alex, opened 2024-08-01)", said)
        self.assertIn("acc_kid_b (Sam, opened 2026-03-01)", said)

    def test_an_unnamed_account_has_no_nickname_key(self):
        result = self._call(account_tools.monzo_get_balance, account_type="joint")
        self.assertNotIn("nickname", result)


class TestTransactionTools(unittest.TestCase):
    def setUp(self):
        self.write(NAMES)
        self.db = _make_db()
        for txn_id, account_id in (("tx_a", "acc_kid_a"), ("tx_b", "acc_kid_b"), ("tx_p", "acc_p")):
            self.db.execute(
                """INSERT INTO monzo_transactions
                   (id, account_id, account_type, created, amount, currency, description,
                    merchant_name, category, notes, settled)
                   VALUES (?, ?, 'kids', '2026-02-01T10:00:00Z', -500, 'GBP',
                           'TUCK SHOP', 'Tuck Shop', 'shopping', '', '2026-02-01')""",
                (txn_id, account_id),
            )

    def test_a_nickname_filters_the_listing(self):
        result = _read_call(transaction_tools.monzo_list_transactions, self.db, account_id="alex")
        self.assertEqual(result["account_id"], "acc_kid_a")
        self.assertEqual(
            [(t["id"], t.get("nickname")) for t in result["transactions"]], [("tx_a", "Alex")]
        )

    def test_each_row_carries_its_accounts_nickname_when_it_has_one(self):
        result = _read_call(transaction_tools.monzo_search_transactions, self.db, query="tuck")
        self.assertEqual(
            {t["id"]: t.get("nickname") for t in result["transactions"]},
            {"tx_a": "Alex", "tx_b": "Sam", "tx_p": None},
        )


class TestSpending(unittest.TestCase):
    def test_a_nickname_picks_one_childs_spending(self):
        self.write({"acc_kid_b": "Sam"})
        result = run_spending(make_db(LINKED_ACCOUNT_TXNS), month="2026-02", account_id="Sam")
        self.assertEqual((result["account_id"], result["grand_total"]), ("acc_kid_b", 3.0))
