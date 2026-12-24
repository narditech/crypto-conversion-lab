from decimal import Decimal

import pytest

from conftest import make_order, make_wallet, register

from crypto_conversion_lab import app as app_module


# --- auth -------------------------------------------------------------------
def test_register_login_and_me(client):
    headers = register(client)
    assert client.get("/me", headers=headers).json()["email"] == "ana@example.com"
    r = client.post("/auth/login", json={
        "email": "ana@example.com", "password": "correct horse battery"})
    assert r.status_code == 200 and r.json()["token"]


def test_login_errors_do_not_leak_account_existence(client):
    register(client)
    wrong_pw = client.post("/auth/login", json={
        "email": "ana@example.com", "password": "wrong password!"})
    unknown = client.post("/auth/login", json={
        "email": "ghost@example.com", "password": "wrong password!"})
    assert wrong_pw.status_code == unknown.status_code == 401
    assert wrong_pw.json() == unknown.json()


def test_tampered_and_missing_tokens_rejected(client):
    headers = register(client)
    token = headers["Authorization"].removeprefix("Bearer ")
    tampered = token[:-2] + ("aa" if not token.endswith("aa") else "bb")
    assert client.get("/me", headers={"Authorization": f"Bearer {tampered}"}).status_code == 401
    assert client.get("/me").status_code == 401


def test_duplicate_registration_conflicts(client):
    register(client)
    r = client.post("/auth/register", json={
        "email": "ana@example.com", "password": "another password"})
    assert r.status_code == 409


# --- ownership / IDOR ---------------------------------------------------------
def test_foreign_wallet_and_order_are_404_not_403(client):
    ana = register(client, "ana@example.com")
    bob = register(client, "bob@example.com")
    order, btc, _ = make_order(client, ana)
    for url in (f"/wallets/{btc['id']}", f"/orders/{order['id']}"):
        assert client.get(url, headers=bob).status_code == 404
    assert client.post(f"/orders/{order['id']}/execute", headers=bob).status_code == 404
    assert client.post(f"/orders/{order['id']}/cancel", headers=bob).status_code == 404
    assert client.patch(f"/wallets/{btc['id']}", json={"label": "x"},
                        headers=bob).status_code == 404
    assert client.delete(f"/wallets/{btc['id']}", headers=bob).status_code == 404
    # And Bob cannot quote against Ana's wallet either.
    bob_usdt = make_wallet(client, bob, "USDT")
    r = client.post("/quotes", json={
        "from_wallet_id": btc["id"], "to_wallet_id": bob_usdt["id"],
        "amount": "0.1"}, headers=bob)
    assert r.status_code == 404


# --- conversions --------------------------------------------------------------
def test_quote_math_is_decimal_exact_with_fee(client):
    headers = register(client)
    order, _, _ = make_order(client, headers, amount="0.5")
    # 0.5 BTC * 97000 = 48500 USDT gross; 25 bps fee -> 48378.75
    assert Decimal(order["rate"]) == Decimal("97000")
    assert order["fee_bps"] == 25
    assert Decimal(order["amount_out"]) == Decimal("48378.750000")
    assert order["status"] == "pending"


def test_execute_moves_balances_once(client):
    headers = register(client)
    order, btc, usdt = make_order(client, headers, amount="0.5")
    r = client.post(f"/orders/{order['id']}/execute", headers=headers)
    assert r.status_code == 200 and r.json()["status"] == "executed"
    assert Decimal(client.get(f"/wallets/{btc['id']}", headers=headers)
                   .json()["balance"]) == Decimal("0.50000000")
    assert Decimal(client.get(f"/wallets/{usdt['id']}", headers=headers)
                   .json()["balance"]) == Decimal("48378.750000")
    # Second execute: conflict, balances untouched.
    assert client.post(f"/orders/{order['id']}/execute",
                       headers=headers).status_code == 409
    assert Decimal(client.get(f"/wallets/{usdt['id']}", headers=headers)
                   .json()["balance"]) == Decimal("48378.750000")


def test_insufficient_funds_rejected_without_state_change(client):
    headers = register(client)
    order, btc, _ = make_order(client, headers, amount="2")  # only 1 BTC held
    r = client.post(f"/orders/{order['id']}/execute", headers=headers)
    assert r.status_code == 422
    assert client.get(f"/orders/{order['id']}", headers=headers).json()["status"] == "pending"
    assert Decimal(client.get(f"/wallets/{btc['id']}", headers=headers)
                   .json()["balance"]) == Decimal("1.00000000")


def test_fiat_and_cross_pairs(client):
    headers = register(client)
    brl = make_wallet(client, headers, "BRL", deposit="10000")
    eth = make_wallet(client, headers, "ETH")
    r = client.post("/quotes", json={
        "from_wallet_id": brl["id"], "to_wallet_id": eth["id"], "amount": "10000"},
        headers=headers)
    assert r.status_code == 201
    # 10000 BRL * 0.19 / 3400 = 0.55882352... ETH gross, minus 25 bps, rounded down.
    expected = (Decimal("10000") * Decimal("0.19") / Decimal("3400")
                * Decimal("0.9975")).quantize(Decimal("0.00000001"),
                                               rounding="ROUND_DOWN")
    assert Decimal(r.json()["amount_out"]) == expected


def test_expired_quote_cannot_execute(client):
    headers = register(client)
    order, _, _ = make_order(client, headers, ttl=0)
    r = client.post(f"/orders/{order['id']}/execute", headers=headers)
    assert r.status_code == 409
    assert client.get(f"/orders/{order['id']}", headers=headers).json()["status"] == "expired"


# --- idempotency --------------------------------------------------------------
def test_idempotent_replay_returns_original_result(client):
    headers = register(client)
    order, _, usdt = make_order(client, headers)
    key = {**headers, "Idempotency-Key": "agent-retry-1"}
    first = client.post(f"/orders/{order['id']}/execute", headers=key)
    replay = client.post(f"/orders/{order['id']}/execute", headers=key)
    assert first.status_code == replay.status_code == 200
    assert first.json() == replay.json()
    balance = Decimal(client.get(f"/wallets/{usdt['id']}", headers=headers)
                      .json()["balance"])
    assert balance == Decimal(order["amount_out"])  # credited once, not twice


def test_idempotency_key_reuse_with_different_payload_conflicts(client):
    headers = register(client)
    order1, _, _ = make_order(client, headers)
    order2, _, _ = make_order(client, headers)
    key = {**headers, "Idempotency-Key": "same-key"}
    assert client.post(f"/orders/{order1['id']}/execute", headers=key).status_code == 200
    assert client.post(f"/orders/{order2['id']}/execute", headers=key).status_code == 409


# --- safe partial PATCH ---------------------------------------------------------
def test_patch_absent_vs_null(client):
    headers = register(client)
    wallet = make_wallet(client, headers, "BTC")
    r = client.patch(f"/wallets/{wallet['id']}",
                     json={"label": "treasury", "slippage_tolerance_bps": 75},
                     headers=headers)
    assert r.json()["label"] == "treasury"
    assert r.json()["slippage_tolerance_bps"] == 75
    # Absent fields stay; explicit null clears nullable, rejected otherwise.
    r = client.patch(f"/wallets/{wallet['id']}", json={"note": "cold"},
                     headers=headers)
    assert r.json()["label"] == "treasury" and r.json()["note"] == "cold"
    r = client.patch(f"/wallets/{wallet['id']}", json={"label": None}, headers=headers)
    assert r.status_code == 200 and r.json()["label"] is None
    r = client.patch(f"/wallets/{wallet['id']}",
                     json={"slippage_tolerance_bps": None}, headers=headers)
    assert r.status_code == 422
    r = client.patch(f"/wallets/{wallet['id']}", json={"balance": "999"},
                     headers=headers)
    assert r.status_code == 422  # balances are not patchable, ever


def test_order_status_state_machine(client):
    headers = register(client)
    order, _, _ = make_order(client, headers)
    # Cannot PATCH straight to executed: execution moves money, PATCH does not.
    assert client.patch(f"/orders/{order['id']}", json={"status": "executed"},
                        headers=headers).status_code == 422
    assert client.patch(f"/orders/{order['id']}", json={"status": "pending"},
                        headers=headers).status_code == 200  # no-op
    r = client.patch(f"/orders/{order['id']}", json={"status": "cancelled"},
                     headers=headers)
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    # Terminal states are terminal.
    assert client.patch(f"/orders/{order['id']}", json={"status": "pending"},
                        headers=headers).status_code == 422
    assert client.post(f"/orders/{order['id']}/execute",
                       headers=headers).status_code == 409


# --- conflicts ------------------------------------------------------------------
def test_cannot_close_wallet_with_pending_orders(client):
    headers = register(client)
    order, btc, _ = make_order(client, headers)
    assert client.delete(f"/wallets/{btc['id']}", headers=headers).status_code == 409
    client.post(f"/orders/{order['id']}/cancel", headers=headers)
    r = client.delete(f"/wallets/{btc['id']}", headers=headers)
    assert r.status_code == 200 and r.json()["closed"] is True


# --- limits -------------------------------------------------------------------
@pytest.mark.parametrize("ttl", [301, 1e9, -1, "NaN", "Infinity"])
def test_quote_lifetime_is_bounded(client, ttl):
    headers = register(client)
    btc = make_wallet(client, headers, "BTC", deposit="1")
    usdt = make_wallet(client, headers, "USDT")
    r = client.post("/quotes", json={
        "from_wallet_id": btc["id"], "to_wallet_id": usdt["id"],
        "amount": "0.1", "ttl_seconds": ttl}, headers=headers)
    assert r.status_code == 422
    assert client.get("/orders", headers=headers).json() == []


def test_quote_that_would_pay_nothing_is_refused(client):
    headers = register(client)
    btc = make_wallet(client, headers, "BTC", deposit="1")
    usd = make_wallet(client, headers, "USD")
    r = client.post("/quotes", json={
        "from_wallet_id": btc["id"], "to_wallet_id": usd["id"],
        "amount": "0.00000001"}, headers=headers)
    assert r.status_code == 422


@pytest.mark.parametrize("body", [
    {"slippage_tolerance_bps": "abc"}, {"slippage_tolerance_bps": 50.7},
    {"slippage_tolerance_bps": True}, {"slippage_tolerance_bps": 1001}, {"label": {"a": 1}}])
def test_patch_rejects_values_of_the_wrong_type(client, body):
    headers = register(client)
    wallet = make_wallet(client, headers, "BTC")
    assert client.patch(f"/wallets/{wallet['id']}", json=body, headers=headers).status_code == 422
    assert client.get(f"/wallets/{wallet['id']}", headers=headers).json() == wallet


def test_oversized_deposit_is_refused(client):
    headers = register(client)
    wallet = make_wallet(client, headers, "BTC")
    assert client.post(f"/wallets/{wallet['id']}/deposit", json={"amount": "1e30"},
                       headers=headers).status_code == 422


def test_login_hashes_the_password_for_an_unknown_email_too(client, monkeypatch):
    checked = []
    monkeypatch.setattr(app_module, "verify_password",
                        lambda password, stored: checked.append(stored) or False)
    r = client.post("/auth/login", json={"email": "nobody@example.com", "password": "nope-nope"})
    assert r.status_code == 401 and len(checked) == 1
