"""TOCTOU races: exactly one racer wins, balances move exactly once."""
import threading
from decimal import Decimal

from conftest import make_order, register
from fastapi.testclient import TestClient

from crypto_conversion_lab import app as app_module


def race(client, calls):
    """Run HTTP calls concurrently, one TestClient per thread."""
    results = [None] * len(calls)

    def run(i, method, url, headers):
        with TestClient(app_module.app) as c:
            results[i] = getattr(c, method)(url, headers=headers).status_code

    threads = [threading.Thread(target=run, args=(i, *call))
               for i, call in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return sorted(results)


def test_double_execute_race_moves_money_once(client):
    headers = register(client)
    order, btc, usdt = make_order(client, headers, amount="0.5")
    url = f"/orders/{order['id']}/execute"
    assert race(client, [("post", url, headers)] * 8) == [200] + [409] * 7
    assert Decimal(client.get(f"/wallets/{btc['id']}", headers=headers)
                   .json()["balance"]) == Decimal("0.50000000")
    assert Decimal(client.get(f"/wallets/{usdt['id']}", headers=headers)
                   .json()["balance"]) == Decimal(order["amount_out"])


def test_execute_vs_cancel_race_exactly_one_wins(client):
    headers = register(client)
    order, btc, usdt = make_order(client, headers, amount="0.5")
    results = race(client, [
        ("post", f"/orders/{order['id']}/execute", headers),
        ("post", f"/orders/{order['id']}/cancel", headers),
    ])
    assert results == [200, 409]
    final = client.get(f"/orders/{order['id']}", headers=headers).json()
    btc_balance = Decimal(client.get(f"/wallets/{btc['id']}", headers=headers)
                          .json()["balance"])
    usdt_balance = Decimal(client.get(f"/wallets/{usdt['id']}", headers=headers)
                           .json()["balance"])
    if final["status"] == "executed":
        assert btc_balance == Decimal("0.50000000")
        assert usdt_balance == Decimal(order["amount_out"])
    else:
        assert final["status"] == "cancelled"
        assert btc_balance == Decimal("1.00000000")
        assert usdt_balance == Decimal("0.000000")
