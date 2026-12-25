"""Nano (XNO) settle-leg tests for the Flask middleware.

The verification logic is exercised against a MOCKED node (nano.set_rpc) so the
suite is deterministic and offline. Each test controls what block_info /
account_history return and asserts the middleware fails closed except on a fully
verified send. The mock answers `confirmed` as a STRING ("true"/"false"), the
way a real Nano node's RPC does.
"""

import unittest
import sqlite3
from unittest import mock

from flask import Flask, jsonify

from openclaw_x402 import nano as nano_mod
from openclaw_x402 import middleware as middleware_module

SEND_HASH = "AAAA1111BBBB2222CCCC3333DDDD4444EEEE5555FFFF6666AAAABBBBCCCCDDDD".lower()
SEND_HASH_2 = "BBBB2222CCCC3333DDDD4444EEEE5555FFFF6666AAAA1111CCCCDDDDEEEEFFFF".lower()
PAY_TO = "nano_1111111111111111111111111111111111111111111111111111hifc8npp"
RECEIVE_HASH = "5555CCCCDDDD4444EEEE3333FFFF2222GGGG1111HHHH0000IIII9999JJJJ8888".lower()
SENDER = "nano_3sender00000000000000000000000000000000000000000000000000"


def make_db():
    """Return a db_func backed by an in-memory sqlite connection."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row

    def db():
        return conn
    return db


def make_valid_node(amount_raw, pay_to=PAY_TO, cemented=True,
                    send_subtype="send", dest=None, confirmed="true",
                    has_receive=True, send_hash=None):
    """Return an rpc transport that answers like a public Nano node for a valid send.

    `amount_raw` may be an int (one send) or a dict {send_hash: amount}.
    """
    sends = amount_raw if isinstance(amount_raw, dict) else {send_hash or SEND_HASH: amount_raw}
    receives = {}
    for i, h in enumerate(sends):
        receives[("%064x" % (0xabc0 + i))] = h

    def send_block(h):
        return {
            "contents": {
                "type": "state",
                "account": SENDER,
                "link_as_account": dest if dest is not None else pay_to,
            },
            "subtype": send_subtype,
            "amount": str(sends[h]),
            "confirmed": confirmed,
            "height": "100",
        }

    def rpc(action, **params):
        if action == "block_info":
            h = params.get("hash")
            if h in sends:
                return send_block(h)
            if h in receives:
                return {"subtype": "receive", "contents": {"link": receives[h]},
                        "amount": str(sends[receives[h]])}
            return {}
        if action == "account_info":
            return {"confirmation_height": "100" if cemented else "99"}
        if action == "account_history":
            if has_receive:
                return {"history": [{"hash": rh, "amount": str(sends[sh])}
                                    for rh, sh in receives.items()]}
            return {"history": []}
        return {}
    return rpc


def make_app(nano_price="0.5", configure_nano=True, usdc_price="1000", db_func=None):
    app = Flask(__name__)
    x402 = middleware_module.X402Middleware(app, treasury="0xdeadbeef", db_func=db_func)

    @app.route("/premium")
    @x402.premium(price=usdc_price, description="Premium endpoint",
                  nano_price=nano_price if configure_nano else None)
    def premium_endpoint():
        return jsonify({"ok": True})

    @app.route("/other")
    @x402.premium(price=usdc_price, description="Other endpoint",
                  nano_price=nano_price if configure_nano else None)
    def other_endpoint():
        return jsonify({"ok": True})

    @app.route("/free")
    @x402.premium(price="0", description="Free endpoint",
                  nano_price=nano_price if configure_nano else None)
    def free_endpoint():
        return jsonify({"ok": True})

    return app


def fetch_challenge(client, path="/premium"):
    """Do the 402 first round; return (tagged amount, challenge token)."""
    r = client.get(path)
    assert r.status_code == 402
    nano = r.get_json()["x402"]["nano"]
    return int(nano["accepts"][0]["amount"]), nano["challenge"]


def pay(client, token, send_hash=SEND_HASH, path="/premium"):
    headers = {"X-NANO-PAYMENT": send_hash}
    if token is not None:
        headers["X-NANO-CHALLENGE"] = token
    return client.get(path, headers=headers)


class _Base(unittest.TestCase):
    def setUp(self):
        nano_mod.set_rpc(None)
        nano_mod.clear_cache()
        self.addCleanup(lambda: nano_mod.set_rpc(None))
        self.addCleanup(lambda: nano_mod.clear_cache())
        self.db = make_db()
        for name, value in (("NANO_TREASURY", PAY_TO),
                            ("NANO_REQUIRE_CEMENTED", True),
                            ("NANO_REQUIRE_RECEIVE", False)):
            p = mock.patch.object(middleware_module, name, value)
            p.start()
            self.addCleanup(p.stop)

    def _client(self, configure_nano=True):
        return make_app(configure_nano=configure_nano, db_func=self.db).test_client()


class NanoPaymentTests(_Base):
    def test_valid_nano_send_is_accepted(self):
        c = self._client()
        amount, token = fetch_challenge(c)
        nano_mod.set_rpc(make_valid_node(amount_raw=amount))
        r = pay(c, token)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json(), {"ok": True})

    def test_payment_logged_with_sender_and_xno_currency(self):
        c = self._client()
        amount, token = fetch_challenge(c)
        nano_mod.set_rpc(make_valid_node(amount_raw=amount))
        self.assertEqual(pay(c, token).status_code, 200)
        row = self.db().execute(
            "SELECT payer_address, currency, tx_hash FROM x402_payments").fetchone()
        self.assertEqual(tuple(row), (SENDER, "XNO", SEND_HASH))

    def test_replayed_hash_is_refused_second_time(self):
        c = self._client()
        amount, token = fetch_challenge(c)
        nano_mod.set_rpc(make_valid_node(amount_raw=amount))
        self.assertEqual(pay(c, token).status_code, 200)
        # Same hash and same token again: refused (already spent).
        self.assertEqual(pay(c, token).status_code, 402)

    def test_no_header_fails_closed_even_when_rail_configured(self):
        nano_mod.set_rpc(make_valid_node(amount_raw=5 * 10 ** 29))
        self.assertEqual(self._client().get("/premium").status_code, 402)

    def test_underpaid_send_is_refused(self):
        c = self._client()
        _, token = fetch_challenge(c)
        nano_mod.set_rpc(make_valid_node(amount_raw=1 * 10 ** 26))  # 0.1 < 0.5
        self.assertEqual(pay(c, token).status_code, 402)

    def test_wrong_destination_is_refused(self):
        c = self._client()
        amount, token = fetch_challenge(c)
        nano_mod.set_rpc(make_valid_node(
            amount_raw=amount,
            dest="nano_3other000000000000000000000000000000000000000000000000"))
        self.assertEqual(pay(c, token).status_code, 402)

    def test_send_not_matching_issued_challenge_is_refused(self):
        # A real, confirmed send to the treasury for the plain (untagged) price
        # does not satisfy the tagged challenge.
        c = self._client()
        _, token = fetch_challenge(c)
        nano_mod.set_rpc(make_valid_node(amount_raw=5 * 10 ** 29))
        self.assertEqual(pay(c, token).status_code, 402)

    def test_malformed_hash_is_refused_before_rpc(self):
        def boom(action, **params):
            raise AssertionError("RPC must not be called for a malformed hash")
        c = self._client()
        _, token = fetch_challenge(c)
        nano_mod.set_rpc(boom)
        self.assertEqual(pay(c, token, send_hash="not-a-64-hex-hash").status_code, 402)

    def test_unreadable_block_is_refused_not_served(self):
        def broken(action, **params):
            raise RuntimeError("node down")
        c = self._client()
        _, token = fetch_challenge(c)
        nano_mod.set_rpc(broken)
        self.assertEqual(pay(c, token).status_code, 402)

    def test_valid_send_to_route_that_did_not_opt_in_is_refused(self):
        nano_mod.set_rpc(make_valid_node(amount_raw=5 * 10 ** 29))
        c = self._client(configure_nano=False)
        self.assertEqual(pay(c, None).status_code, 402)

    def test_free_route_stays_accessible(self):
        nano_mod.set_rpc(make_valid_node(amount_raw=5 * 10 ** 29))
        c = self._client()
        self.assertEqual(pay(c, None, path="/free").status_code, 200)

    def test_402_carries_nano_accept_and_real_challenge_token(self):
        r = self._client().get("/premium")
        self.assertEqual(r.status_code, 402)
        nano = r.get_json()["x402"]["nano"]
        self.assertEqual(nano["accepts"][0]["network"], "nano:mainnet")
        self.assertEqual(nano["accepts"][0]["asset"], "XNO")
        self.assertEqual(nano["accepts"][0]["payTo"], PAY_TO)
        # The challenge field is the signed token, not the route path.
        self.assertNotEqual(nano["challenge"], "/premium")
        self.assertEqual(nano["challenge"].count("."), 1)


class NanoChallengeBindingTests(_Base):
    """Review point 1: the binding is per challenge (per payer), not per route."""

    def test_concurrent_quote_does_not_invalidate_earlier_payer(self):
        alice, bob = self._client(), self._client()
        a_amount, a_token = fetch_challenge(alice)
        b_amount, b_token = fetch_challenge(bob)  # newer quote on the same route
        self.assertNotEqual(a_amount, b_amount)
        nano_mod.set_rpc(make_valid_node(amount_raw={SEND_HASH: a_amount,
                                                     SEND_HASH_2: b_amount}))
        self.assertEqual(pay(alice, a_token, SEND_HASH).status_code, 200)
        self.assertEqual(pay(bob, b_token, SEND_HASH_2).status_code, 200)

    def test_client_without_challenge_cannot_use_someone_elses_hash(self):
        alice, mallory = self._client(), self._client()
        a_amount, _ = fetch_challenge(alice)
        nano_mod.set_rpc(make_valid_node(amount_raw=a_amount))
        # Mallory read Alice's hash from the treasury's public history.
        self.assertEqual(pay(mallory, None, SEND_HASH).status_code, 402)

    def test_replay_across_payers_with_own_challenge_is_refused(self):
        alice, mallory = self._client(), self._client()
        a_amount, a_token = fetch_challenge(alice)
        _, m_token = fetch_challenge(mallory)
        nano_mod.set_rpc(make_valid_node(amount_raw=a_amount))
        # Before Alice claims: Mallory's own challenge has a different tagged
        # amount, so Alice's send does not satisfy it.
        self.assertEqual(pay(mallory, m_token, SEND_HASH).status_code, 402)
        self.assertEqual(pay(alice, a_token, SEND_HASH).status_code, 200)
        # After: even with Alice's token, the hash is spent.
        self.assertEqual(pay(mallory, a_token, SEND_HASH).status_code, 402)

    def test_forged_token_is_refused_before_rpc(self):
        calls = []

        def counting(action, **params):
            calls.append(action)
            return {}
        c = self._client()
        _, token = fetch_challenge(c)
        body, sig = token.split(".")
        nano_mod.set_rpc(counting)
        self.assertEqual(pay(c, body + "." + sig[::-1]).status_code, 402)
        self.assertEqual(pay(c, "garbage").status_code, 402)
        self.assertEqual(calls, [])

    def test_token_for_another_route_is_refused(self):
        c = self._client()
        amount, token = fetch_challenge(c, path="/other")
        nano_mod.set_rpc(make_valid_node(amount_raw=amount))
        self.assertEqual(pay(c, token, path="/premium").status_code, 402)
        self.assertEqual(pay(c, token, path="/other").status_code, 200)

    def test_expired_token_is_refused(self):
        c = self._client()
        amount, token = fetch_challenge(c)
        nano_mod.set_rpc(make_valid_node(amount_raw=amount))
        real_time = middleware_module.time.time
        with mock.patch.object(middleware_module.time, "time",
                               lambda: real_time() + 10 ** 6):
            self.assertEqual(pay(c, token).status_code, 402)


class NanoStatelessChallengeTests(_Base):
    """Review point 5: an unauthenticated 402 writes no database row."""

    def _row_counts(self):
        db = self.db()
        tables = [r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%'").fetchall()]
        return {t: db.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0] for t in tables}

    def test_no_row_per_unauthenticated_402(self):
        c = self._client()
        before = self._row_counts()
        for _ in range(50):
            self.assertEqual(c.get("/premium").status_code, 402)
        self.assertEqual(self._row_counts(), before)
        self.assertNotIn("nano_challenges", before)
        self.assertEqual(self.db().total_changes, 0)


class NanoConfirmedParsingTests(_Base):
    """Review point 2: `confirmed` is a string in node RPC responses."""

    def test_string_confirmed_false_is_refused(self):
        c = self._client()
        amount, token = fetch_challenge(c)
        nano_mod.set_rpc(make_valid_node(amount_raw=amount, confirmed="false"))
        self.assertEqual(pay(c, token).status_code, 402)

    def test_string_confirmed_true_is_accepted(self):
        c = self._client()
        amount, token = fetch_challenge(c)
        nano_mod.set_rpc(make_valid_node(amount_raw=amount, confirmed="true"))
        self.assertEqual(pay(c, token).status_code, 200)

    def test_is_confirmed_values(self):
        for v in ("true", "TRUE", True):
            self.assertTrue(nano_mod.is_confirmed(v), v)
        for v in ("false", "False", "", "0", "1", None, False, 1):
            self.assertFalse(nano_mod.is_confirmed(v), v)


class NanoReceiveCheckTests(_Base):
    """Review point 3: a missing receive is never cached."""

    def test_missing_receive_is_not_cached(self):
        state = {"received": False}
        amount = 5 * 10 ** 29
        base = make_valid_node(amount_raw=amount)

        def node(action, **params):
            if action == "account_history" and not state["received"]:
                return {"history": []}
            return base(action, **params)
        nano_mod.set_rpc(node)
        rh, _ = nano_mod.find_linked_receive(PAY_TO, SEND_HASH)
        self.assertIsNone(rh)
        self.assertNotIn(SEND_HASH, nano_mod._linked_cache)
        state["received"] = True  # treasury pockets the send later
        rh, ramt = nano_mod.find_linked_receive(PAY_TO, SEND_HASH)
        self.assertIsNotNone(rh)
        self.assertEqual(int(ramt), amount)

    def test_payment_settles_once_receive_appears_when_required(self):
        with mock.patch.object(middleware_module, "NANO_REQUIRE_RECEIVE", True):
            c = self._client()
            amount, token = fetch_challenge(c)
            nano_mod.set_rpc(make_valid_node(amount_raw=amount, has_receive=False))
            self.assertEqual(pay(c, token).status_code, 402)  # not pocketed yet
            nano_mod.set_rpc(make_valid_node(amount_raw=amount, has_receive=True))
            self.assertEqual(pay(c, token).status_code, 200)  # not stranded

    def test_receive_not_required_by_default(self):
        c = self._client()
        amount, token = fetch_challenge(c)
        nano_mod.set_rpc(make_valid_node(amount_raw=amount, has_receive=False))
        self.assertEqual(pay(c, token).status_code, 200)


class NanoRequireCementedTests(_Base):
    """NANO_REQUIRE_CEMENTED (on by default) refuses an uncemented send."""

    def test_cemented_required_by_default_in_config(self):
        from openclaw_x402 import config
        with mock.patch.dict("os.environ", {}, clear=False):
            import os
            os.environ.pop("NANO_REQUIRE_CEMENTED", None)
            import importlib
            fresh = importlib.reload(config)
            self.assertTrue(fresh.NANO_REQUIRE_CEMENTED)

    def test_uncemented_send_refused_when_finality_required(self):
        c = self._client()
        amount, token = fetch_challenge(c)
        nano_mod.set_rpc(make_valid_node(amount_raw=amount, cemented=False))
        self.assertEqual(pay(c, token).status_code, 402)

    def test_cemented_send_accepted_when_finality_required(self):
        c = self._client()
        amount, token = fetch_challenge(c)
        nano_mod.set_rpc(make_valid_node(amount_raw=amount, cemented=True))
        self.assertEqual(pay(c, token).status_code, 200)

    def test_uncemented_send_accepted_when_only_confirmation_required(self):
        with mock.patch.object(middleware_module, "NANO_REQUIRE_CEMENTED", False):
            c = self._client()
            amount, token = fetch_challenge(c)
            nano_mod.set_rpc(make_valid_node(amount_raw=amount, cemented=False))
            self.assertEqual(pay(c, token).status_code, 200)


class NanoAmountConversionTests(unittest.TestCase):
    """Raw amounts reach 39 digits; nothing may round them to 28."""

    def test_raw_to_xno_is_exact_above_28_digits(self):
        raw = 1234567890123456789012345678901  # > 2**53, 31 digits
        self.assertEqual(nano_mod.raw_to_xno(raw), "1.234567890123456789012345678901")
        # A 1.5 XNO price with a dust tag, as a receipt records it.
        self.assertEqual(nano_mod.raw_to_xno(1500000000000000000000000123456),
                         "1.500000000000000000000000123456")
        self.assertEqual(nano_mod.raw_to_xno(10 ** 25), "0.00001")
        self.assertEqual(nano_mod.raw_to_xno(10 ** 30), "1")
        self.assertEqual(nano_mod.raw_to_xno(0), "0")

    def test_xno_to_raw_is_exact_and_round_trips(self):
        raw = 1234567890123456789012345678901
        self.assertEqual(nano_mod.xno_to_raw("1.234567890123456789012345678901"), raw)
        self.assertEqual(nano_mod.xno_to_raw(nano_mod.raw_to_xno(raw)), raw)
        self.assertEqual(nano_mod.xno_to_raw("0.00001"), 10 ** 25)
        with self.assertRaises(ValueError):
            nano_mod.xno_to_raw("0.0000000000000000000000000000001")
        with self.assertRaises(ValueError):
            nano_mod.xno_to_raw("-1")


class PaymentTableMigrationTests(unittest.TestCase):
    """Review point 4: an existing pre-Nano database gains `currency`."""

    OLD_SCHEMA = """
        CREATE TABLE x402_payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            payer_address TEXT NOT NULL,
            endpoint TEXT NOT NULL,
            amount_usdc TEXT NOT NULL,
            tx_hash TEXT,
            network TEXT DEFAULT 'eip155:8453',
            description TEXT,
            created_at REAL NOT NULL
        )
    """

    def test_migration_from_old_schema(self):
        db = make_db()
        conn = db()
        conn.execute(self.OLD_SCHEMA)
        conn.execute(
            "INSERT INTO x402_payments (payer_address, endpoint, amount_usdc, "
            "tx_hash, description, created_at) VALUES ('0xold', '/p', '1', "
            "'0x1', 'old row', 1.0)")
        conn.commit()

        mw = middleware_module.X402Middleware(Flask(__name__), treasury="0xabc", db_func=db)
        self.assertTrue(mw._payment_table_created)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(x402_payments)")]
        self.assertIn("currency", cols)
        # Old rows default to USDC; new USDC and XNO inserts both succeed.
        mw._log_payment("0xnew", "/p", "1000", "0x2", "usdc row")
        mw._log_payment(SENDER, "/p", "0.5", SEND_HASH, "nano row", currency="XNO")
        rows = conn.execute(
            "SELECT payer_address, currency FROM x402_payments ORDER BY id").fetchall()
        self.assertEqual([tuple(r) for r in rows],
                         [("0xold", "USDC"), ("0xnew", "USDC"), (SENDER, "XNO")])
        # Running setup again on the migrated table is a no-op.
        middleware_module.X402Middleware(Flask(__name__), treasury="0xabc", db_func=db)


if __name__ == "__main__":
    unittest.main()
