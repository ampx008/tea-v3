"""tea-v3 app.py 測試

第一個測試重現 2026-12-11 實測發現的單號撞號 bug：
單號只精確到秒，同一秒內建立兩張同類型單據會 UNIQUE constraint 失敗。
"""
import os
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    import app

    if os.path.exists(app.DB_FILE):
        os.remove(app.DB_FILE)
    app.init_db()
    return TestClient(app.app)


def seed(client):
    client.post("/api/entities", json={"name": "測試茶行", "type": "SUPPLIER"})
    client.post(
        "/api/products",
        json={
            "sku": "TEA-001",
            "name": "高山烏龍",
            "category": "烏龍茶",
            "origin": "阿里山",
            "vintage": 2026,
            "base_unit": "斤",
            "price": 1200,
            "location": "A-01",
            "safe_stock": 10,
            "prod_type": "RAW",
        },
    )
    return client.get("/api/products").json()[0]["id"]


def test_rapid_same_type_orders_do_not_collide(client):
    pid = seed(client)
    order_nos = []
    for _ in range(5):
        r = client.post(
            "/api/orders",
            json={
                "type": "IN",
                "entity_id": 1,
                "items": [{"product_id": pid, "qty": 10, "unit_price": 50}],
            },
        )
        assert r.status_code == 200, r.text
        order_nos.append(r.json()["order_no"])
    assert len(set(order_nos)) == 5


def test_weighted_average_cost(client):
    pid = seed(client)
    client.post(
        "/api/orders",
        json={"type": "IN", "entity_id": 1,
              "items": [{"product_id": pid, "qty": 100, "unit_price": 50}]},
    )
    client.post(
        "/api/orders",
        json={"type": "IN", "entity_id": 1,
              "items": [{"product_id": pid, "qty": 100, "unit_price": 70}]},
    )
    prod = client.get("/api/products").json()[0]
    assert prod["current_stock"] == 200
    assert prod["avg_cost"] == 60


def test_oversell_blocked(client):
    pid = seed(client)
    client.post(
        "/api/orders",
        json={"type": "IN", "entity_id": 1,
              "items": [{"product_id": pid, "qty": 10, "unit_price": 50}]},
    )
    r = client.post(
        "/api/orders",
        json={"type": "OUT", "entity_id": 1,
              "items": [{"product_id": pid, "qty": 999, "unit_price": 120}]},
    )
    assert r.status_code == 400
    assert "庫存不足" in r.json()["detail"]


def test_void_restores_stock(client):
    pid = seed(client)
    client.post(
        "/api/orders",
        json={"type": "IN", "entity_id": 1,
              "items": [{"product_id": pid, "qty": 100, "unit_price": 50}]},
    )
    out = client.post(
        "/api/orders",
        json={"type": "OUT", "entity_id": 1,
              "items": [{"product_id": pid, "qty": 30, "unit_price": 120}]},
    ).json()
    assert client.get("/api/products").json()[0]["current_stock"] == 70
    client.post(f"/api/orders/{out['order_no']}/void")
    assert client.get("/api/products").json()[0]["current_stock"] == 100
