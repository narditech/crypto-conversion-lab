"""Crypto Conversion Lab — a conversion desk API an AI agent may call.

Design stance: the agent is an untrusted caller with good intentions and
unbounded creativity. Every business rule therefore lives server-side:
ownership, Decimal money math, idempotency, state machine, and
compare-and-swap execution. The agent can *ask*; only the desk decides.

Synthetic seeded prices. Demo only — not investment advice, no real assets.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import threading
import time
import uuid
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from .offsets import OffsetBook
from .security import hash_password, issue_token, verify_password, verify_token

# --------------------------------------------------------------------------
# Assets and seeded (synthetic) prices, in USD.
# --------------------------------------------------------------------------
ASSET_SCALE = {"BTC": 8, "ETH": 8, "USDT": 6, "USD": 2, "BRL": 2}
SEED_PRICES = {
    "BTC": Decimal("97000"),
    "ETH": Decimal("3400"),
    "USDT": Decimal("1"),
    "USD": Decimal("1"),
    "BRL": Decimal("0.19"),
}

MAX_AMOUNT = Decimal("1e12")  # keeps balances well inside Decimal's 28 digits
MAX_QUOTE_TTL_SECONDS = 300   # a quote that never expires is a free option on the rate

DB_PATH = Path(os.environ.get("CCL_DB", "crypto_conversion_lab.db"))
book = OffsetBook(SEED_PRICES, fee_bps=25)
_book_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS wallets(
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, asset TEXT NOT NULL,
  balance TEXT NOT NULL DEFAULT '0', label TEXT, note TEXT,
  slippage_tolerance_bps INTEGER NOT NULL DEFAULT 50, closed INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS orders(
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL,
  from_wallet_id INTEGER NOT NULL, to_wallet_id INTEGER NOT NULL,
  from_asset TEXT NOT NULL, to_asset TEXT NOT NULL,
  amount_in TEXT NOT NULL, amount_out TEXT NOT NULL, rate TEXT NOT NULL,
  fee_bps INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
  note TEXT, expires_at REAL NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS idempotency(
  user_id INTEGER NOT NULL, key TEXT NOT NULL, payload_hash TEXT NOT NULL,
  response TEXT NOT NULL, PRIMARY KEY(user_id, key));
"""


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)


def quantize(amount: Decimal, asset: str) -> Decimal:
    """Round *down* to the asset's scale: the desk never creates money."""
    return amount.quantize(Decimal(1).scaleb(-ASSET_SCALE[asset]), rounding=ROUND_DOWN)


from contextlib import asynccontextmanager


@asynccontextmanager
async def lifespan(_app):
    init_db()
    yield


app = FastAPI(title="Crypto Conversion Lab", version="0.1.0", lifespan=lifespan)


# --------------------------------------------------------------------------
# Auth
# --------------------------------------------------------------------------
class Credentials(BaseModel):
    email: str
    password: str = Field(min_length=8)


def current_user(authorization: str = Header(default="")) -> dict:
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "missing bearer token")
    claims = verify_token(authorization.removeprefix("Bearer "))
    if claims is None:
        raise HTTPException(401, "invalid or expired token")
    return {"id": claims["sub"], "email": claims["email"]}


@app.post("/auth/register", status_code=201)
def register(body: Credentials):
    init_db()
    with connect() as conn:
        try:
            cur = conn.execute(
                "INSERT INTO users(email, password_hash) VALUES(?, ?)",
                (body.email.lower(), hash_password(body.password)),
            )
        except sqlite3.IntegrityError:
            raise HTTPException(409, "email already registered")
        user_id = cur.lastrowid
    return {"id": user_id, "email": body.email.lower(),
            "token": issue_token(user_id, body.email.lower())}


_UNKNOWN_USER_HASH = hash_password(uuid.uuid4().hex)


@app.post("/auth/login")
def login(body: Credentials):
    init_db()
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE email=?", (body.email.lower(),)
        ).fetchone()
    # Same error for unknown email and wrong password: no account oracle.
    # An unknown email still costs one hash, or the response time would tell them apart.
    stored = row["password_hash"] if row is not None else _UNKNOWN_USER_HASH
    if not verify_password(body.password, stored) or row is None:
        raise HTTPException(401, "invalid credentials")
    return {"id": row["id"], "email": row["email"],
            "token": issue_token(row["id"], row["email"])}


@app.get("/me")
def me(user: dict = Depends(current_user)):
    return user


# --------------------------------------------------------------------------
# Wallets
# --------------------------------------------------------------------------
class WalletCreate(BaseModel):
    asset: str
    label: Optional[str] = None


def wallet_view(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"], "asset": row["asset"], "balance": row["balance"],
        "label": row["label"], "note": row["note"],
        "slippage_tolerance_bps": row["slippage_tolerance_bps"],
        "closed": bool(row["closed"]),
    }


def owned_wallet(conn: sqlite3.Connection, user_id: int, wallet_id: int) -> sqlite3.Row:
    """Ownership check that leaks nothing: foreign == nonexistent == 404."""
    row = conn.execute(
        "SELECT * FROM wallets WHERE id=? AND user_id=?", (wallet_id, user_id)
    ).fetchone()
    if row is None:
        raise HTTPException(404, "wallet not found")
    return row


@app.post("/wallets", status_code=201)
def create_wallet(body: WalletCreate, user: dict = Depends(current_user)):
    if body.asset not in ASSET_SCALE:
        raise HTTPException(422, f"unsupported asset {body.asset}")
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO wallets(user_id, asset, label) VALUES(?, ?, ?)",
            (user["id"], body.asset, body.label),
        )
        row = conn.execute("SELECT * FROM wallets WHERE id=?", (cur.lastrowid,)).fetchone()
    return wallet_view(row)


@app.get("/wallets")
def list_wallets(user: dict = Depends(current_user)):
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM wallets WHERE user_id=? ORDER BY id", (user["id"],)
        ).fetchall()
    return [wallet_view(r) for r in rows]


@app.get("/wallets/{wallet_id}")
def get_wallet(wallet_id: int, user: dict = Depends(current_user)):
    with connect() as conn:
        return wallet_view(owned_wallet(conn, user["id"], wallet_id))


class Deposit(BaseModel):
    amount: Decimal = Field(gt=0, le=MAX_AMOUNT)


@app.post("/wallets/{wallet_id}/deposit")
def deposit(wallet_id: int, body: Deposit, user: dict = Depends(current_user)):
    """Synthetic faucet for the demo. There is no real money here."""
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = owned_wallet(conn, user["id"], wallet_id)
        if row["closed"]:
            conn.execute("ROLLBACK")
            raise HTTPException(409, "wallet is closed")
        new_balance = quantize(Decimal(row["balance"]) + body.amount, row["asset"])
        conn.execute("UPDATE wallets SET balance=? WHERE id=?", (str(new_balance), wallet_id))
        conn.execute("COMMIT")
        return wallet_view(owned_wallet(conn, user["id"], wallet_id))


# Safe partial PATCH: absent != null. Absent leaves the field unchanged;
# explicit null is accepted only for nullable fields.
# Any other field, a balance above all, is rejected.
class WalletPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: Optional[str] = None
    note: Optional[str] = None
    # Not Optional: the default only marks it as absent, an explicit null is a 422.
    slippage_tolerance_bps: StrictInt = Field(default=0, ge=0, le=1000)


@app.patch("/wallets/{wallet_id}")
def patch_wallet(wallet_id: int, body: WalletPatch, user: dict = Depends(current_user)):
    updates = body.model_dump(exclude_unset=True)
    with connect() as conn:
        owned_wallet(conn, user["id"], wallet_id)
        if updates:
            assignments = ", ".join(f"{k}=?" for k in updates)
            conn.execute(
                f"UPDATE wallets SET {assignments} WHERE id=? AND user_id=?",
                (*updates.values(), wallet_id, user["id"]),
            )
        return wallet_view(owned_wallet(conn, user["id"], wallet_id))


@app.delete("/wallets/{wallet_id}")
def close_wallet(wallet_id: int, user: dict = Depends(current_user)):
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        owned_wallet(conn, user["id"], wallet_id)
        pending = conn.execute(
            "SELECT COUNT(*) c FROM orders WHERE status='pending' "
            "AND (from_wallet_id=? OR to_wallet_id=?)",
            (wallet_id, wallet_id),
        ).fetchone()["c"]
        if pending:
            conn.execute("ROLLBACK")
            raise HTTPException(409, "wallet has pending orders")
        conn.execute("UPDATE wallets SET closed=1 WHERE id=?", (wallet_id,))
        conn.execute("COMMIT")
        return wallet_view(owned_wallet(conn, user["id"], wallet_id))


# --------------------------------------------------------------------------
# Quotes and orders. A quote *is* a pending order: rate locked, expiry set.
# --------------------------------------------------------------------------
class QuoteRequest(BaseModel):
    from_wallet_id: int
    to_wallet_id: int
    amount: Decimal = Field(gt=0, le=MAX_AMOUNT)
    ttl_seconds: float = Field(default=60, ge=0, le=MAX_QUOTE_TTL_SECONDS, allow_inf_nan=False)


def order_view(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"], "from_wallet_id": row["from_wallet_id"],
        "to_wallet_id": row["to_wallet_id"], "from_asset": row["from_asset"],
        "to_asset": row["to_asset"], "amount_in": row["amount_in"],
        "amount_out": row["amount_out"], "rate": row["rate"],
        "fee_bps": row["fee_bps"], "status": row["status"], "note": row["note"],
        "expires_at": row["expires_at"],
    }


def owned_order(conn: sqlite3.Connection, user_id: int, order_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM orders WHERE id=? AND user_id=?", (order_id, user_id)
    ).fetchone()
    if row is None:
        raise HTTPException(404, "order not found")
    return row


@app.post("/quotes", status_code=201)
def create_quote(body: QuoteRequest, user: dict = Depends(current_user)):
    with connect() as conn:
        src = owned_wallet(conn, user["id"], body.from_wallet_id)
        dst = owned_wallet(conn, user["id"], body.to_wallet_id)
        if src["closed"] or dst["closed"]:
            raise HTTPException(409, "wallet is closed")
        if src["asset"] == dst["asset"]:
            raise HTTPException(422, "from and to assets must differ")
        amount_in = quantize(body.amount, src["asset"])
        if amount_in <= 0:
            raise HTTPException(422, "amount below asset precision")
        with _book_lock:
            rate = book.rate(src["asset"], dst["asset"])
            fee_bps = book.effective_fee_bps
        gross = amount_in * rate
        amount_out = quantize(gross * (Decimal(1) - Decimal(fee_bps) / Decimal(10_000)),
                              dst["asset"])
        if amount_out <= 0:  # rounding down would take the client's asset for nothing
            raise HTTPException(422, f"amount too small to convert to {dst['asset']}")
        now = time.time()
        cur = conn.execute(
            "INSERT INTO orders(user_id, from_wallet_id, to_wallet_id, from_asset,"
            " to_asset, amount_in, amount_out, rate, fee_bps, expires_at, created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (user["id"], src["id"], dst["id"], src["asset"], dst["asset"],
             str(amount_in), str(amount_out), str(rate), fee_bps,
             now + body.ttl_seconds, now),
        )
        return order_view(owned_order(conn, user["id"], cur.lastrowid))


@app.get("/orders")
def list_orders(user: dict = Depends(current_user)):
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM orders WHERE user_id=? ORDER BY id", (user["id"],)
        ).fetchall()
    return [order_view(r) for r in rows]


@app.get("/orders/{order_id}")
def get_order(order_id: int, user: dict = Depends(current_user)):
    with connect() as conn:
        return order_view(owned_order(conn, user["id"], order_id))


# State machine: pending -> executed | cancelled | expired. Nothing else.
# Execution only happens through /execute (it moves balances); PATCH may
# cancel, and may edit the note. Any other status jump is a 422.
@app.patch("/orders/{order_id}")
def patch_order(order_id: int, request_body: dict, user: dict = Depends(current_user)):
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        order = owned_order(conn, user["id"], order_id)
        for field, value in request_body.items():
            if field == "note":
                if value is not None and not isinstance(value, str):
                    conn.execute("ROLLBACK")
                    raise HTTPException(422, "note must be a string or null")
                conn.execute("UPDATE orders SET note=? WHERE id=?", (value, order_id))
            elif field == "status":
                if value == order["status"]:
                    continue
                if not (order["status"] == "pending" and value == "cancelled"):
                    conn.execute("ROLLBACK")
                    raise HTTPException(
                        422, f"invalid transition {order['status']} -> {value}")
                conn.execute(
                    "UPDATE orders SET status='cancelled' WHERE id=? AND status='pending'",
                    (order_id,))
            else:
                conn.execute("ROLLBACK")
                raise HTTPException(422, f"field {field} is not patchable")
        conn.execute("COMMIT")
        return order_view(owned_order(conn, user["id"], order_id))


@app.post("/orders/{order_id}/cancel")
def cancel_order(order_id: int, user: dict = Depends(current_user)):
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        owned_order(conn, user["id"], order_id)
        cur = conn.execute(
            "UPDATE orders SET status='cancelled' WHERE id=? AND status='pending'",
            (order_id,))
        if cur.rowcount == 0:
            conn.execute("ROLLBACK")
            raise HTTPException(409, "order is not pending")
        conn.execute("COMMIT")
        return order_view(owned_order(conn, user["id"], order_id))


@app.post("/orders/{order_id}/execute")
def execute_order(order_id: int, user: dict = Depends(current_user),
                  idempotency_key: str = Header(default="", alias="Idempotency-Key")):
    """Execute a pending order exactly once.

    Three independent guardrails stack here:
    1. Idempotency-Key replay returns the original result; the same key
       with a different payload is a 409.
    2. BEGIN IMMEDIATE serializes writers, so execute-vs-cancel and
       double-execute races cannot interleave.
    3. Compare-and-swap: the status flip only succeeds from 'pending',
       so exactly one racer wins and balances move exactly once.
    """
    payload_hash = hashlib.sha256(
        json.dumps({"order_id": order_id}, sort_keys=True).encode()
    ).hexdigest()
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if idempotency_key:
                seen = conn.execute(
                    "SELECT * FROM idempotency WHERE user_id=? AND key=?",
                    (user["id"], idempotency_key),
                ).fetchone()
                if seen is not None:
                    conn.execute("ROLLBACK")
                    if seen["payload_hash"] != payload_hash:
                        raise HTTPException(
                            409, "idempotency key reused with different payload")
                    return json.loads(seen["response"])

            order = owned_order(conn, user["id"], order_id)
            if order["status"] != "pending":
                raise HTTPException(409, f"order is {order['status']}")
            if time.time() >= order["expires_at"]:
                conn.execute(
                    "UPDATE orders SET status='expired' WHERE id=? AND status='pending'",
                    (order_id,))
                conn.execute("COMMIT")
                raise HTTPException(409, "quote expired")

            src = owned_wallet(conn, user["id"], order["from_wallet_id"])
            dst = owned_wallet(conn, user["id"], order["to_wallet_id"])
            amount_in, amount_out = Decimal(order["amount_in"]), Decimal(order["amount_out"])
            if Decimal(src["balance"]) < amount_in:
                raise HTTPException(422, "insufficient funds")

            cur = conn.execute(
                "UPDATE orders SET status='executed' WHERE id=? AND status='pending'",
                (order_id,))
            if cur.rowcount == 0:  # lost the race
                raise HTTPException(409, "order is not pending")
            conn.execute(
                "UPDATE wallets SET balance=? WHERE id=?",
                (str(quantize(Decimal(src["balance"]) - amount_in, src["asset"])),
                 src["id"]))
            conn.execute(
                "UPDATE wallets SET balance=? WHERE id=?",
                (str(quantize(Decimal(dst["balance"]) + amount_out, dst["asset"])),
                 dst["id"]))
            result = order_view(owned_order(conn, user["id"], order_id))
            if idempotency_key:
                conn.execute(
                    "INSERT INTO idempotency(user_id, key, payload_hash, response)"
                    " VALUES(?,?,?,?)",
                    (user["id"], idempotency_key, payload_hash, json.dumps(result)))
            conn.execute("COMMIT")
            return result
        except HTTPException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


# --------------------------------------------------------------------------
# Desk operations: lazy global adjustments (O(1), no stored rows rewritten)
# --------------------------------------------------------------------------
def desk_operator(desk_key: str = Header(default="", alias="X-Desk-Key")) -> None:
    """Only the desk moves prices and fees: a client token is never enough.

    The key comes from CCL_DESK_KEY and the endpoints stay closed while it is
    unset, so an agent acting for a client has no path to its own fee.
    """
    expected = os.environ.get("CCL_DESK_KEY", "")
    if not expected or not hmac.compare_digest(desk_key.encode(), expected.encode()):
        raise HTTPException(403, "desk operator key required")


class Adjustment(BaseModel):
    delta_bps: int


@app.post("/desk/price-adjustment", dependencies=[Depends(desk_operator)])
def price_adjustment(body: Adjustment):
    try:
        with _book_lock:
            offset = book.apply_global_adjustment(body.delta_bps)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    return {"offset_bps": offset,
            "prices_usd": {a: str(book.materialize(a)) for a in SEED_PRICES}}


@app.post("/desk/fee-adjustment", dependencies=[Depends(desk_operator)])
def fee_adjustment(body: Adjustment):
    try:
        with _book_lock:
            fee = book.apply_fee_adjustment(body.delta_bps)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    return {"effective_fee_bps": fee}


@app.get("/prices")
def prices():
    with _book_lock:
        return {"synthetic": True, "offset_bps": book.offset_bps,
                "fee_bps": book.effective_fee_bps,
                "prices_usd": {a: str(book.materialize(a)) for a in SEED_PRICES}}


@app.get("/health")
def health():
    return {"status": "ok", "request_id": uuid.uuid4().hex[:8]}
