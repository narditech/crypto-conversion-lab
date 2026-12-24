import time
from decimal import Decimal

import pytest

from conftest import DESK, make_order, register
from crypto_conversion_lab.offsets import OffsetBook

PRICES = {"BTC": Decimal("97000"), "ETH": Decimal("3400"), "USDT": Decimal("1")}


def test_global_adjustment_materializes_correctly():
    book = OffsetBook(PRICES)
    book.apply_global_adjustment(50)   # +0.50%
    book.apply_global_adjustment(-20)  # net +0.30%
    assert book.offset_bps == 30
    assert book.materialize("BTC") == Decimal("97000") * Decimal("1.003")
    assert book.materialize("USDT") == Decimal("1.003")


def test_adjustment_is_constant_work_regardless_of_book_size():
    small = OffsetBook(PRICES)
    big = OffsetBook({f"A{i}": Decimal(i + 1) for i in range(100_000)})
    for book in (small, big):
        before = book.adjustments
        start = time.perf_counter()
        for _ in range(10_000):
            book.apply_global_adjustment(1)
        elapsed = time.perf_counter() - start
        assert book.adjustments - before == 10_000  # one op per adjustment
        assert elapsed < 0.5  # 10k adjustments, no per-asset rewriting


def test_fee_offset_changes_what_client_receives():
    book = OffsetBook(PRICES, fee_bps=25)
    assert book.effective_fee_bps == 25
    book.apply_fee_adjustment(75)
    assert book.effective_fee_bps == 100
    book.apply_fee_adjustment(-500)  # floored at zero, never negative
    assert book.effective_fee_bps == 0


def test_offset_never_rewrites_issued_quotes(client):
    headers = register(client)
    issued, _, _ = make_order(client, headers, amount="0.5")
    # Desk widens fees globally *after* the quote was issued.
    r = client.post("/desk/fee-adjustment", json={"delta_bps": 75}, headers=DESK)
    assert r.json()["effective_fee_bps"] == 100
    # The stored quote is untouched history...
    stored = client.get(f"/orders/{issued['id']}", headers=headers).json()
    assert stored["fee_bps"] == 25
    assert stored["amount_out"] == issued["amount_out"]
    # ...while new quotes materialize the new fee.
    fresh, _, _ = make_order(client, headers, amount="0.5")
    assert fresh["fee_bps"] == 100
    assert Decimal(fresh["amount_out"]) < Decimal(issued["amount_out"])


def test_price_adjustment_endpoint_shifts_whole_book(client):
    r = client.post("/desk/price-adjustment", json={"delta_bps": 100}, headers=DESK)
    prices = r.json()["prices_usd"]
    assert Decimal(prices["BTC"]) == Decimal("97000") * Decimal("1.01")
    assert Decimal(prices["ETH"]) == Decimal("3400") * Decimal("1.01")


@pytest.mark.parametrize("path", ["/desk/price-adjustment", "/desk/fee-adjustment"])
def test_desk_endpoints_are_closed_when_no_key_is_configured(client, monkeypatch, path):
    monkeypatch.delenv("CCL_DESK_KEY")
    assert client.post(path, json={"delta_bps": 1}, headers={"X-Desk-Key": ""}).status_code == 403
    assert client.post(path, json={"delta_bps": 1}, headers=DESK).status_code == 403


@pytest.mark.parametrize("path, delta", [("/desk/price-adjustment", -10_000),
                                         ("/desk/fee-adjustment", 9_975)])
def test_adjustments_that_break_quotes_are_refused(client, path, delta):
    before = client.get("/prices").json()
    assert client.post(path, json={"delta_bps": delta}, headers=DESK).status_code == 422
    assert client.get("/prices").json() == before
