import os
import tempfile

os.environ["CCL_DB"] = os.path.join(tempfile.mkdtemp(), "test.db")
os.environ["CCL_DESK_KEY"] = "test-desk-key"

import pytest
from fastapi.testclient import TestClient

from crypto_conversion_lab import app as app_module


@pytest.fixture()
def client():
    # Fresh DB and a pristine price book for every test.
    if app_module.DB_PATH.exists():
        app_module.DB_PATH.unlink()
    for suffix in ("-wal", "-shm"):
        p = app_module.DB_PATH.with_name(app_module.DB_PATH.name + suffix)
        if p.exists():
            p.unlink()
    app_module.book._offset_bps = 0
    app_module.book._fee_offset_bps = 0
    app_module.init_db()
    with TestClient(app_module.app) as c:
        yield c


DESK = {"X-Desk-Key": "test-desk-key"}


def register(client, email="ana@example.com", password="correct horse battery"):
    r = client.post("/auth/register", json={"email": email, "password": password})
    assert r.status_code == 201, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def make_wallet(client, headers, asset, deposit=None):
    r = client.post("/wallets", json={"asset": asset}, headers=headers)
    assert r.status_code == 201, r.text
    wallet = r.json()
    if deposit is not None:
        r = client.post(f"/wallets/{wallet['id']}/deposit",
                        json={"amount": str(deposit)}, headers=headers)
        assert r.status_code == 200, r.text
        wallet = r.json()
    return wallet


def make_order(client, headers, amount="0.5", ttl=60):
    btc = make_wallet(client, headers, "BTC", deposit="1")
    usdt = make_wallet(client, headers, "USDT")
    r = client.post("/quotes", json={
        "from_wallet_id": btc["id"], "to_wallet_id": usdt["id"],
        "amount": amount, "ttl_seconds": ttl}, headers=headers)
    assert r.status_code == 201, r.text
    return r.json(), btc, usdt
