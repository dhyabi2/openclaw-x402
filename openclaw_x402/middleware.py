"""
OpenClaw x402 Flask Middleware.

Drop-in x402 payment enforcement for any Flask API.
Supports free mode ($0 pricing), real USDC payments via Coinbase facilitator,
and graceful degradation when x402 libraries are not installed.

Usage:
    from openclaw_x402 import X402Middleware

    x402 = X402Middleware(app, treasury="0xYourAddress")

    @app.route("/api/premium/data")
    @x402.premium(price="10000", description="Premium data export")
    def premium_data():
        return jsonify({"data": "..."})
"""

import base64
import functools
import hashlib
import hmac
import json
import logging
import secrets
import time
from decimal import Decimal

from flask import jsonify, request

from .config import (
    X402_NETWORK, USDC_BASE, FACILITATOR_URL, SWAP_INFO,
    is_free, has_cdp_credentials,
    NANO_TREASURY, NANO_REQUIRE_CEMENTED, NANO_REQUIRE_RECEIVE,
    NANO_CHALLENGE_TTL, NANO_CHALLENGE_SECRET,
)

log = logging.getLogger("openclaw_x402")

# Key for the stateless (HMAC-signed) Nano challenge tokens. A 402 writes
# nothing to the database: the challenge (route, tagged amount, treasury,
# expiry, nonce) travels inside a token the server signed, and the payer echoes
# it back in X-NANO-CHALLENGE. See _issue_challenge / _read_challenge.
_NANO_CHALLENGE_KEY = (
    NANO_CHALLENGE_SECRET.encode() if NANO_CHALLENGE_SECRET else secrets.token_bytes(32)
)
_MAX_CHALLENGE_TOKEN_LEN = 1024


def _b64e(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))

# Try importing x402 Flask helpers (optional dependency)
try:
    from x402.flask import x402_middleware as _x402_mw
    X402_LIB_AVAILABLE = True
except ImportError:
    X402_LIB_AVAILABLE = False
    log.info("x402 Flask library not installed — running in manual mode")


class X402Middleware:
    """
    x402 payment middleware for Flask.

    Args:
        app: Flask application (or None, call init_app later)
        treasury: Base chain address to receive payments
        db_func: Optional callable returning a DB connection (for payment logging)
    """

    def __init__(self, app=None, treasury="", db_func=None):
        self.treasury = treasury
        self.db_func = db_func
        self._payment_table_created = False
        if app is not None:
            self.init_app(app)

    def init_app(self, app):
        """Register x402 routes and middleware on the Flask app."""
        self.app = app
        self._ensure_payment_table()
        self._register_routes(app)
        log.info(
            "OpenClaw x402 initialized: treasury=%s, x402_lib=%s",
            self.treasury[:10] + "..." if self.treasury else "NOT SET",
            X402_LIB_AVAILABLE,
        )

    def _ensure_payment_table(self):
        """Create x402_payments table if DB function is provided."""
        if not self.db_func or self._payment_table_created:
            return
        try:
            db = self.db_func()
            db.execute("""
                CREATE TABLE IF NOT EXISTS x402_payments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    payer_address TEXT NOT NULL,
                    endpoint TEXT NOT NULL,
                    amount_usdc TEXT NOT NULL,
                    tx_hash TEXT,
                    network TEXT DEFAULT 'eip155:8453',
                    currency TEXT DEFAULT 'USDC',
                    description TEXT,
                    created_at REAL NOT NULL
                )
            """)
            # Migration: databases created before the Nano leg have no
            # `currency` column, and CREATE TABLE IF NOT EXISTS does not add it.
            # Without this, every INSERT (USDC included) would fail on them.
            cols = [r[1] for r in db.execute("PRAGMA table_info(x402_payments)").fetchall()]
            if "currency" not in cols:
                db.execute(
                    "ALTER TABLE x402_payments ADD COLUMN currency TEXT DEFAULT 'USDC'"
                )
            # Nano spent-hash ledger: a block hash may be consumed exactly once.
            # The UNIQUE constraint is what defeats replay - a second attempt
            # to serve the same send hash fails the INSERT and is refused.
            db.execute("""
                CREATE TABLE IF NOT EXISTS nano_spent (
                    send_hash TEXT PRIMARY KEY,
                    consumed_at REAL NOT NULL,
                    path TEXT NOT NULL
                )
            """)
            # No challenge table: challenges are stateless signed tokens, so
            # an unauthenticated 402 never writes a row.
            db.commit()
            self._payment_table_created = True
        except Exception as e:
            log.warning("Failed to create x402_payments table: %s", e)

    def _register_routes(self, app):
        """Register x402 status endpoint."""

        @app.route("/api/x402/status")
        def x402_status():
            return jsonify({
                "x402_enabled": True,
                "x402_lib": X402_LIB_AVAILABLE,
                "cdp_configured": has_cdp_credentials(),
                "network": X402_NETWORK,
                "facilitator": FACILITATOR_URL,
                "treasury": self.treasury,
                "swap_info": SWAP_INFO,
            })

    def premium(self, price="0", description="Premium endpoint", nano_price=None):
        """
        Decorator to enforce x402 payment on a route.

        If price is "0", requests pass through freely (proving the flow).
        If price is non-zero:
          - With x402 lib: uses Coinbase facilitator for verification
          - Without x402 lib: returns 402 with manual payment instructions

        When `nano_price` (an XNO amount, e.g. "0.0005") is given AND NANO_TREASURY
        is configured, the route also accepts a Nano (XNO) settlement: the 402
        carries a nano:mainnet accept with a unique tagged raw amount and a
        signed `challenge` token. A request with an `X-NANO-PAYMENT` header (the
        send block hash) AND that token echoed in `X-NANO-CHALLENGE` is served
        only when the send verifies on chain for exactly the token's amount
        (see openclaw_x402.nano.verify_send) and the hash was never spent. Any
        other request still fails closed with a 402.

        Args:
            price: USDC atomic units (6 decimals). "10000" = $0.01
            description: Human-readable endpoint description
            nano_price: optional XNO amount string to also accept on the Nano rail.
        """
        nano_accept = bool(nano_price and NANO_TREASURY)

        def decorator(f):
            @functools.wraps(f)
            def wrapper(*args, **kwargs):
                # Free mode — pass through
                if is_free(price):
                    return f(*args, **kwargs)

                # Nano rail first: a verified XNO send settles the request
                # directly, with nothing to relay and fail-closed otherwise.
                if nano_accept:
                    sent, reason = self._verify_nano_payment(
                        nano_price, description, request.path
                    )
                    if sent:
                        return f(*args, **kwargs)
                    # Only log a warning when the request actually presented an
                    # X-NANO-PAYMENT header and was refused. A normal 402 with no
                    # header is the expected first round of the handshake, not
                    # noise worth a WARNING on every miss.
                    nano_header_present = bool(
                        request.headers.get("X-NANO-PAYMENT", "").strip()
                    )
                    if reason and nano_header_present:
                        log.warning(
                            "Rejected Nano payment for %s: %s", request.path, reason
                        )

                # Check for x402 payment header
                payment_header = request.headers.get("X-PAYMENT", "").strip()

                # SECURITY (fail closed): the facilitator verification path is
                # not actually wired here — the imported x402 middleware is never
                # invoked — so an X-PAYMENT header must NEVER be trusted on its
                # own. Previously, with the x402 lib installed, ANY non-empty
                # X-PAYMENT header was logged as "x402-verified" and granted free
                # access. Until real on-chain/facilitator settlement verification
                # is implemented, every unverified request gets a 402.
                if payment_header:
                    log.warning(
                        "Rejected unverified X-PAYMENT header for %s "
                        "(facilitator verification not implemented; failing closed)",
                        request.path,
                    )
                return self._payment_required(price, description, nano_price)

            return wrapper
        return decorator

    def _verify_nano_payment(self, nano_price, description, path):
        """Return (accepted, reason) for an X-NANO-PAYMENT attempt.

        Works only when NANO_TREASURY is set. The request must carry the send
        block hash in `X-NANO-PAYMENT` and the signed challenge token it was
        quoted in `X-NANO-CHALLENGE`. The token is checked first (signature,
        expiry, route, treasury) with no RPC and no database access; the send is
        then verified on chain for exactly the token's tagged amount, and its
        hash is consumed atomically (UNIQUE insert). Each payer's challenge is
        independent, so a concurrent quote by someone else cannot invalidate it,
        and a client holding no challenge - or a different one - cannot claim
        another payer's send. Anything else - no header, a malformed hash, a
        missing/forged/expired token, an unreadable block, an underpaid,
        misaddressed or already-spent send - is refused (fail closed).
        """
        if not NANO_TREASURY:
            return False, "nano rail not configured"
        from .nano import verify_send, valid_block_hash

        block_hash = request.headers.get("X-NANO-PAYMENT", "").strip()
        if not block_hash:
            return False, "no X-NANO-PAYMENT block hash"
        if not valid_block_hash(block_hash):
            # Malformed header: refuse before spending any RPC on it. This also
            # keeps the independent-read amplification cost away from junk input.
            return False, "malformed block hash (not 64 hex)"

        if not self.db_func:
            # No durable store => cannot consume a hash safely. Fail closed so
            # a send can never be replayed on this rail.
            return False, "nano rail requires a payment store (db_func) to consume sends"

        # Bind the send to the challenge this payer was issued. The token is
        # verified before any RPC, so junk or foreign tokens cost nothing.
        token = request.headers.get("X-NANO-CHALLENGE", "").strip()
        if not token:
            return False, "no X-NANO-CHALLENGE token"
        expected, why = self._read_challenge(token, path)
        if expected is None:
            return False, why

        # price is an XNO decimal string; convert to raw for the floor check.
        base_amount_raw = str(int(Decimal(str(nano_price)) * (Decimal(10) ** 30)))

        try:
            receipt = verify_send(
                block_hash, NANO_TREASURY, base_amount_raw,
                require_cemented=NANO_REQUIRE_CEMENTED,
                check_receive=NANO_REQUIRE_RECEIVE,
                exact_amount=expected,
            )
        except Exception as e:  # node unreachable -> uncertainty -> fail closed
            return False, "nano verify error: %s" % e

        if receipt.get("settled") is not True:
            return False, "; ".join(receipt.get("reasons", [])) or "nano payment not settled"

        # Atomically consume the send hash. If it was already spent (or the
        # store is unavailable), refuse - a single send may not pay for more
        # than one served request, and a hash read from the treasury's own
        # public history may not be replayed by anyone.
        if not self._consume_send(block_hash, path):
            return False, "send hash already spent"

        # Accounting: the payer is the SENDER of the block, never the treasury.
        sender = receipt.get("proof", {}).get("from") or receipt.get("proof", {}).get("to", "")
        self._log_payment(
            sender,
            path,
            receipt.get("amount_xno", nano_price),
            block_hash,
            description + " (nano)",
            currency="XNO",
        )
        return True, None

    def _issue_challenge(self, path, base_amount_raw):
        """Issue a stateless Nano challenge; return (token, tagged_amount_raw).

        Nano has no memo field, so a send is bound to its challenge by giving
        each challenge a *unique* raw amount: the quoted price plus a random
        dust tag in the low-order raw. The challenge (route, tagged amount,
        treasury, expiry, nonce) is carried in an HMAC-signed token handed to
        this payer only, so issuing it writes nothing to the database. Only a
        send of exactly that amount, presented with that token, settles it.
        """
        # A random dust tag in [0, 10**18) raw keeps the exact amount unique
        # while staying astronomically below the price (a nano_price is normally
        # >= 0.00001 XNO = 10**25 raw), so the tag never confuses the price.
        tagged = int(base_amount_raw) + secrets.randbelow(10 ** 18)
        payload = json.dumps({
            "v": 1,
            "p": path,
            "a": str(tagged),
            "t": NANO_TREASURY,
            "e": int(time.time() + NANO_CHALLENGE_TTL),
            "n": secrets.token_hex(8),
        }, separators=(",", ":"), sort_keys=True).encode()
        sig = hmac.new(_NANO_CHALLENGE_KEY, payload, hashlib.sha256).digest()
        return _b64e(payload) + "." + _b64e(sig), tagged

    def _read_challenge(self, token, path):
        """Verify a challenge token; return (tagged_amount_raw, None) or (None, reason)."""
        if len(token) > _MAX_CHALLENGE_TOKEN_LEN or token.count(".") != 1:
            return None, "malformed challenge token"
        body, _, sig = token.partition(".")
        try:
            payload = _b64d(body)
            given = _b64d(sig)
        except Exception:
            return None, "malformed challenge token"
        want = hmac.new(_NANO_CHALLENGE_KEY, payload, hashlib.sha256).digest()
        if not hmac.compare_digest(want, given):
            return None, "challenge token signature invalid"
        try:
            c = json.loads(payload)
            amount = int(c["a"])
            expires = float(c["e"])
        except Exception:
            return None, "malformed challenge token"
        if c.get("v") != 1:
            return None, "unsupported challenge token version"
        if c.get("p") != path:
            return None, "challenge token issued for another route"
        if c.get("t") != NANO_TREASURY:
            return None, "challenge token issued for another treasury"
        if expires <= time.time():
            return None, "challenge token expired"
        return amount, None

    def _consume_send(self, send_hash, path):
        """Atomically mark a send hash as spent. Returns True if it was free.

        The PRIMARY KEY on nano_spent.send_hash means two concurrent requests
        bearing the same send hash race the INSERT; exactly one wins, the other
        gets IntegrityError and is refused. This is what stops a single send
        from paying for unlimited requests, and what stops anyone replaying a
        hash they read from the treasury's public history.
        """
        if not self.db_func:
            # No DB configured: fail safe by refusing (a middleware with no
            # durable store cannot prove a hash was not already spent).
            return False
        try:
            db = self.db_func()
            db.execute(
                "INSERT INTO nano_spent (send_hash, consumed_at, path) VALUES (?, ?, ?)",
                (send_hash, time.time(), path),
            )
            db.commit()
            return True
        except Exception:
            # UNIQUE violation (or any store error) => already spent / unsafe.
            return False

    def _payment_required(self, price, description, nano_price=None):
        """Return HTTP 402 with x402 payment instructions."""
        x402 = {
            "version": "1",
            "network": X402_NETWORK,
            "asset": USDC_BASE,
            "payTo": self.treasury,
            "maxAmountRequired": price,
            "facilitator": FACILITATOR_URL,
            "resource": request.url,
            "description": description,
        }
        if nano_price and NANO_TREASURY:
            from .nano import build_challenge
            base_raw = int(Decimal(str(nano_price)) * (Decimal(10) ** 30))
            # Stateless: the challenge lives in the signed token, not in a row.
            token, tagged = self._issue_challenge(request.path, base_raw)
            x402["nano"] = build_challenge(
                request.url, NANO_TREASURY,
                str(tagged),
                description=description + " (XNO)",
            )["resources"][0]
            # The payer sends exactly accepts[0].amount raw, then retries with
            # X-NANO-PAYMENT: <send hash> and X-NANO-CHALLENGE: <this token>.
            x402["nano"]["challenge"] = token
        return jsonify({
            "error": "Payment Required",
            "x402": x402,
        }), 402

    def _log_payment(self, payer, endpoint, amount, tx_hash, description, currency="USDC"):
        """Log a payment to the database."""
        if not self.db_func:
            return
        try:
            db = self.db_func()
            db.execute(
                "INSERT INTO x402_payments (payer_address, endpoint, amount_usdc, tx_hash, currency, description, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (payer, endpoint, amount, tx_hash, currency, description, time.time()),
            )
            db.commit()
        except Exception as e:
            log.warning("Failed to log x402 payment: %s", e)
