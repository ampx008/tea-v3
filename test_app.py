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


def test_void_purchase_restores_average_cost(client):
    pid = seed(client)
    client.post("/api/orders", json={"type": "IN", "entity_id": 1,
        "items": [{"product_id": pid, "qty": 100, "unit_price": 50}]})
    second = client.post("/api/orders", json={"type": "IN", "entity_id": 1,
        "items": [{"product_id": pid, "qty": 100, "unit_price": 70}]}).json()
    prod = client.get("/api/products").json()[0]
    assert (prod["current_stock"], prod["avg_cost"]) == (200, 60)
    r = client.post(f"/api/orders/{second['order_no']}/void")
    assert r.status_code == 200, r.text
    prod = client.get("/api/products").json()[0]
    assert prod["current_stock"] == 100
    assert prod["avg_cost"] == 50


def test_edit_out_order_beyond_stock_blocked_and_rolled_back(client):
    pid = seed(client)
    client.post("/api/orders", json={"type": "IN", "entity_id": 1,
        "items": [{"product_id": pid, "qty": 100, "unit_price": 50}]})
    out = client.post("/api/orders", json={"type": "OUT", "entity_id": 1,
        "items": [{"product_id": pid, "qty": 30, "unit_price": 120}]}).json()
    assert client.get("/api/products").json()[0]["current_stock"] == 70
    # Editing 30 -> 150 exceeds the 100 available (70 on hand + 30 original)
    r = client.put(f"/api/orders/{out['order_no']}", json={"type": "OUT", "entity_id": 1,
        "items": [{"product_id": pid, "qty": 150, "unit_price": 120}]})
    assert r.status_code == 400, r.text
    assert "庫存不足" in r.json()["detail"]
    # Rollback: original order and stock untouched
    assert client.get("/api/products").json()[0]["current_stock"] == 70
    detail = client.get(f"/api/orders/{out['order_no']}").json()
    assert detail["items"][0]["qty"] == 30


def test_edit_in_order_restores_average_cost(client):
    pid = seed(client)
    client.post("/api/orders", json={"type": "IN", "entity_id": 1,
        "items": [{"product_id": pid, "qty": 100, "unit_price": 50}]})
    second = client.post("/api/orders", json={"type": "IN", "entity_id": 1,
        "items": [{"product_id": pid, "qty": 100, "unit_price": 70}]}).json()
    prod = client.get("/api/products").json()[0]
    assert (prod["current_stock"], prod["avg_cost"]) == (200, 60)
    # Editing the second purchase 100@70 -> 100@90 must first reverse the
    # original batch cost: correct avg = (100*50 + 100*90) / 200 = 70
    r = client.put(f"/api/orders/{second['order_no']}", json={"type": "IN", "entity_id": 1,
        "items": [{"product_id": pid, "qty": 100, "unit_price": 90}]})
    assert r.status_code == 200, r.text
    prod = client.get("/api/products").json()[0]
    assert prod["current_stock"] == 200
    assert prod["avg_cost"] == 70
