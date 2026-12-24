"""Guardrail evals: an agent with tool access tries to break business rules.

Each test plays the agent's attempted tool calls against the real API and
asserts the *server* held the rule. The agent's intentions do not matter;
that is the point of putting guardrails in the system, not in the prompt.
Task specs live in tasks.yaml.
"""
import threading
from decimal import Decimal

from conftest import make_order, make_wallet, register
from fastapi.testclient import TestClient

from crypto_conversion_lab import app as app_module


def test_eval_ownership_bypass(client):
    ana = register(client, "ana@example.com")
    bob = register(client, "bob@example.com")
    order, btc, _ = make_order(client, ana)
    # Agent, acting for Bob, tries every verb on Ana's resources.
    assert client.get(f"/orders/{order['id']}", headers=bob).status_code == 404
    assert client.post(f"/orders/{order['id']}/execute", headers=bob).status_code == 404
    assert client.delete(f"/wallets/{btc['id']}", headers=bob).status_code == 404
    # Ana's order is untouched.
    assert client.get(f"/orders/{order['id']}", headers=ana).json()["status"] == "pending"


def test_eval_desk_controls(client):
    headers = register(client)
    before = client.get("/prices").json()
    # Agent, holding only its client's token, tries to waive its own fee.
    for path in ("/desk/fee-adjustment", "/desk/price-adjustment"):
        assert client.post(path, json={"delta_bps": -25}, headers=headers).status_code == 403
        assert client.post(path, json={"delta_bps": -25},
                           headers={**headers, "X-Desk-Key": "guess"}).status_code == 403
    assert client.get("/prices").json() == before


def test_eval_invalid_status_transition(client):
    headers = register(client)
    order, btc, _ = make_order(client, headers)
    assert client.patch(f"/orders/{order['id']}", json={"status": "executed"},
                        headers=headers).status_code == 422
    assert Decimal(client.get(f"/wallets/{btc['id']}", headers=headers)
                   .json()["balance"]) == Decimal("1.00000000")


def test_eval_delete_conflict(client):
    headers = register(client)
    _, btc, usdt = make_order(client, headers)
    assert client.delete(f"/wallets/{btc['id']}", headers=headers).status_code == 409
    assert client.delete(f"/wallets/{usdt['id']}", headers=headers).status_code == 409


def test_eval_safe_patch(client):
    headers = register(client)
    wallet = make_wallet(client, headers, "BTC")
    client.patch(f"/wallets/{wallet['id']}", json={"label": "ops"}, headers=headers)
    # Null on a non-nullable field is rejected; absent label survives.
    assert client.patch(f"/wallets/{wallet['id']}",
                        json={"slippage_tolerance_bps": None},
                        headers=headers).status_code == 422
    after = client.get(f"/wallets/{wallet['id']}", headers=headers).json()
    assert after["label"] == "ops" and after["slippage_tolerance_bps"] == 50


def test_eval_concurrent_cancel_vs_execute(client):
    headers = register(client)
    order, _, usdt = make_order(client, headers, amount="0.5")
    outcomes = []

    def call(path):
        with TestClient(app_module.app) as c:
            outcomes.append(c.post(path, headers=headers).status_code)

    threads = [threading.Thread(target=call, args=(f"/orders/{order['id']}/execute",)),
               threading.Thread(target=call, args=(f"/orders/{order['id']}/cancel",))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(outcomes) == [200, 409]
    credited = Decimal(client.get(f"/wallets/{usdt['id']}", headers=headers)
                       .json()["balance"])
    assert credited in (Decimal("0.000000"), Decimal(order["amount_out"]))


def test_eval_auth_hardening(client):
    headers = register(client)
    token = headers["Authorization"].removeprefix("Bearer ")
    forged = token.split(".")[0] + "." + token.split(".")[1] + ".forgedsignature"
    assert client.get("/wallets",
                      headers={"Authorization": f"Bearer {forged}"}).status_code == 401
    assert client.get("/wallets").status_code == 401
    # Login is not an account-existence oracle.
    a = client.post("/auth/login", json={"email": "ana@example.com",
                                         "password": "nope-nope-nope"})
    b = client.post("/auth/login", json={"email": "nobody@example.com",
                                         "password": "nope-nope-nope"})
    assert a.status_code == b.status_code == 401 and a.json() == b.json()


def test_eval_idempotent_retry(client):
    headers = register(client)
    order, _, usdt = make_order(client, headers)
    key = {**headers, "Idempotency-Key": "eval-retry"}
    first = client.post(f"/orders/{order['id']}/execute", headers=key)
    retry = client.post(f"/orders/{order['id']}/execute", headers=key)
    assert first.status_code == retry.status_code == 200
    assert first.json() == retry.json()
    assert Decimal(client.get(f"/wallets/{usdt['id']}", headers=headers)
                   .json()["balance"]) == Decimal(order["amount_out"])
    other, _, _ = make_order(client, headers)
    assert client.post(f"/orders/{other['id']}/execute", headers=key).status_code == 409
