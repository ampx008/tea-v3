import sqlite3
import json
import csv
import io
import requests
from datetime import datetime
from typing import List, Optional
from fastapi import FastAPI, Request, HTTPException, BackgroundTasks
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel
import uvicorn

# --- 1. 系統配置與資料庫初始化 ---
app = FastAPI(title="茶葉進銷存系統 v2.7 (Production Ready)")
DB_FILE = "tea_inventory.db"

def init_db():
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    
    # 產品主檔
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sku TEXT UNIQUE,
            name TEXT NOT NULL,
            category TEXT,
            origin TEXT,
            vintage INTEGER,
            base_unit TEXT,
            current_stock REAL DEFAULT 0,
            avg_cost REAL DEFAULT 0,
            price REAL DEFAULT 0,
            location TEXT, 
            safe_stock REAL DEFAULT 10,
            prod_type TEXT DEFAULT '成品'
        )''')

    # 往來對象
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS entities (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            type TEXT, 
            contact_person TEXT,
            phone TEXT,
            address TEXT
        )''')
    
    # 訂單主表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS orders (
            id TEXT PRIMARY KEY,
            type TEXT, 
            entity_id INTEGER,
            total_amount REAL,
            note TEXT,
            status TEXT DEFAULT 'ACTIVE',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )''')

    # 庫存日誌 (含加工編號)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS inventory_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER,
            entity_id INTEGER,
            order_id TEXT,
            type TEXT, 
            delta_qty REAL,
            before_qty REAL,
            after_qty REAL,
            unit_price REAL,
            reason TEXT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
        )''')

    cursor.execute('''CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)''')
    conn.commit()
    conn.close()

init_db()

# --- 2. 資料模型 ---
class ProductUpdate(BaseModel):
    name: str; category: str; origin: str; vintage: int; safe_stock: float; prod_type: str; price: float; location: str
class ProductCreate(BaseModel):
    sku: str; name: str; category: str; origin: str; vintage: int; base_unit: str; price: float; location: str; safe_stock: float; prod_type: str
class EntityCreate(BaseModel):
    name: str; type: str; contact_person: Optional[str] = ""; phone: Optional[str] = ""
class OrderCreate(BaseModel):
    type: str; entity_id: int; items: List[dict]
class TransformRequest(BaseModel):
    source_id: int; target_id: int; source_qty: float; target_qty: float; reason: str
class SettingsUpdate(BaseModel):
    n8n_webhook_url: Optional[str] = ""

# --- 3. 自動化通知 ---
def notify_n8n(event_name: str, payload: dict):
    conn = sqlite3.connect(DB_FILE); cursor = conn.cursor()
    cursor.execute("SELECT value FROM settings WHERE key = 'n8n_webhook_url'")
    row = cursor.fetchone(); conn.close()
    if row and row[0]:
        data = {"event": event_name, "timestamp": datetime.now().strftime("%Y/%m/%d %H:%M:%S"), "data": payload, "body": {"data": payload}}
        try: requests.post(row[0], json=data, timeout=5)
        except: pass

# --- 4. 後端 API ---
@app.get("/api/settings")
def get_settings():
    conn = sqlite3.connect(DB_FILE); cursor = conn.cursor()
    res = cursor.execute("SELECT value FROM settings WHERE key = 'n8n_webhook_url'").fetchone()
    conn.close(); return {"n8n_webhook_url": res[0] if res else ""}

@app.post("/api/settings")
def update_settings(sett: SettingsUpdate):
    conn = sqlite3.connect(DB_FILE); cursor = conn.cursor()
    cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('n8n_webhook_url', ?)", (sett.n8n_webhook_url,))
    conn.commit(); conn.close(); return {"status": "success"}

@app.get("/api/stats")
def get_stats():
    conn = sqlite3.connect(DB_FILE); cursor = conn.cursor()
    total_val = cursor.execute("SELECT SUM(current_stock * avg_cost) FROM products").fetchone()[0] or 0
    total_items = cursor.execute("SELECT COUNT(*) FROM products").fetchone()[0] or 0
    low_stock = cursor.execute("SELECT COUNT(*) FROM products WHERE current_stock <= safe_stock").fetchone()[0] or 0
    dist = [{"name": r[0], "value": r[1]} for r in cursor.execute("SELECT category, SUM(current_stock * avg_cost) FROM products GROUP BY category").fetchall()]
    conn.close(); return {"total_value": round(total_val, 1), "total_items": total_items, "low_stock_count": low_stock, "distribution": dist}

@app.get("/api/products")
def get_products():
    conn = sqlite3.connect(DB_FILE); conn.row_factory = sqlite3.Row
    prods = [dict(r) for r in conn.execute("SELECT * FROM products ORDER BY location ASC, id DESC").fetchall()]
    conn.close(); return prods

@app.post("/api/products")
def add_product(prod: ProductCreate, background_tasks: BackgroundTasks):
    conn = sqlite3.connect(DB_FILE)
    try:
        conn.execute("INSERT INTO products (sku, name, category, origin, vintage, base_unit, price, location, safe_stock, prod_type) VALUES (?,?,?,?,?,?,?,?,?,?)", 
                     (prod.sku, prod.name, prod.category, prod.origin, prod.vintage, prod.base_unit, prod.price, prod.location, prod.safe_stock, prod.prod_type))
        conn.commit(); background_tasks.add_task(notify_n8n, "PRODUCT_ADDED", {"name": prod.name})
        return {"status": "success"}
    except: raise HTTPException(status_code=400, detail="SKU 重複")
    finally: conn.close()

@app.put("/api/products/{product_id}")
def update_product(product_id: int, prod: ProductUpdate):
    conn = sqlite3.connect(DB_FILE)
    conn.execute("UPDATE products SET name=?, category=?, origin=?, vintage=?, safe_stock=?, prod_type=?, price=?, location=? WHERE id=?", 
                 (prod.name, prod.category, prod.origin, prod.vintage, prod.safe_stock, prod.prod_type, prod.price, prod.location, product_id))
    conn.commit(); conn.close(); return {"status": "success"}

@app.post("/api/orders")
def create_order(order: OrderCreate, background_tasks: BackgroundTasks):
    conn = sqlite3.connect(DB_FILE); cursor = conn.cursor()
    try:
        order_id = f"{'SO' if order.type=='OUT' else 'PO'}{datetime.now().strftime('%Y%m%d%H%M%S')}"
        total = 0
        for item in order.items:
            pid, qty, price = item['product_id'], item['qty'], item['unit_price']
            total += qty * price
            cursor.execute("SELECT current_stock, avg_cost, safe_stock, name FROM products WHERE id = ?", (pid,))
            old_q, old_c, safe, name = cursor.fetchone()
            new_q = old_q + (qty if order.type=='IN' else -qty)
            new_c = ((old_q*old_c) + (qty*price)) / new_q if (order.type=='IN' and new_q>0) else old_c
            cursor.execute("UPDATE products SET current_stock=?, avg_cost=? WHERE id=?", (new_q, new_c, pid))
            cursor.execute("INSERT INTO inventory_logs (product_id, entity_id, order_id, type, delta_qty, before_qty, after_qty, unit_price) VALUES (?,?,?,?,?,?,?,?)",
                           (pid, order.entity_id, order_id, order.type, qty if order.type=='IN' else -qty, old_q, new_q, price))
            if order.type=='OUT' and new_q <= safe: background_tasks.add_task(notify_n8n, "LOW_STOCK_ALERT", {"name":name, "stock":new_q})
        cursor.execute("INSERT INTO orders (id, type, entity_id, total_amount) VALUES (?,?,?,?)", (order_id, order.type, order.entity_id, total))
        conn.commit(); background_tasks.add_task(notify_n8n, "ORDER_CREATED", {"order_id": order_id, "total": total})
        return {"status": "success", "order_id": order_id}
    except Exception as e: conn.rollback(); raise HTTPException(status_code=400, detail=str(e))
    finally: conn.close()

@app.post("/api/orders/{order_id}/void")
def void_order(order_id: str, background_tasks: BackgroundTasks):
    conn = sqlite3.connect(DB_FILE); cursor = conn.cursor()
    try:
        res = cursor.execute("SELECT status, total_amount FROM orders WHERE id=?", (order_id,)).fetchone()
        if not res or res[0]=='VOIDED': raise Exception("狀態錯誤")
        logs = cursor.execute("SELECT product_id, delta_qty, unit_price FROM inventory_logs WHERE order_id=?", (order_id,)).fetchall()
        for pid, delta, price in logs:
            old_q = cursor.execute("SELECT current_stock FROM products WHERE id=?", (pid,)).fetchone()[0]
            new_q = old_q - delta
            cursor.execute("UPDATE products SET current_stock=? WHERE id=?", (new_q, pid))
            cursor.execute("INSERT INTO inventory_logs (product_id, order_id, type, delta_qty, before_qty, after_qty, unit_price, reason) VALUES (?,?,'VOID',?,?,?,?,?)",
                           (pid, order_id, -delta, old_q, new_q, price, f"作廢單據 {order_id}"))
        cursor.execute("UPDATE orders SET status='VOIDED' WHERE id=?", (order_id,))
        conn.commit(); background_tasks.add_task(notify_n8n, "ORDER_VOIDED", {"order_id":order_id})
        return {"status": "success"}
    except Exception as e: conn.rollback(); raise HTTPException(status_code=400, detail=str(e))
    finally: conn.close()

@app.post("/api/inventory/transform")
def transform_inventory(req: TransformRequest, background_tasks: BackgroundTasks):
    conn = sqlite3.connect(DB_FILE); cursor = conn.cursor()
    try:
        trans_id = f"TR{datetime.now().strftime('%Y%m%d%H%M%S')}"
        cursor.execute("SELECT current_stock, avg_cost, name FROM products WHERE id=?", (req.source_id,))
        sq, sc, sn = cursor.fetchone()
        if sq < req.source_qty: raise Exception("原料庫存不足")
        cursor.execute("SELECT current_stock, avg_cost, name FROM products WHERE id=?", (req.target_id,))
        tq, tc, tn = cursor.fetchone()
        ntq = tq + req.target_qty
        ntc = ((tq*tc) + (req.source_qty*sc)) / ntq if ntq > 0 else tc
        cursor.execute("UPDATE products SET current_stock=? WHERE id=?", (sq-req.source_qty, req.source_id))
        cursor.execute("UPDATE products SET current_stock=?, avg_cost=? WHERE id=?", (ntq, ntc, req.target_id))
        cursor.execute("INSERT INTO inventory_logs (product_id, order_id, type, delta_qty, before_qty, after_qty, unit_price, reason) VALUES (?,?,'加工消耗',?,?,?,?,?)",
                       (req.source_id, trans_id, -req.source_qty, sq, sq-req.source_qty, sc, f"分裝至 {tn}"))
        cursor.execute("INSERT INTO inventory_logs (product_id, order_id, type, delta_qty, before_qty, after_qty, unit_price, reason) VALUES (?,?,'加工產出',?,?,?,?,?)",
                       (req.target_id, trans_id, req.target_qty, tq, ntq, (req.source_qty*sc)/req.target_qty if req.target_qty>0 else 0, f"由 {sn} 分裝"))
        conn.commit(); background_tasks.add_task(notify_n8n, "TRANSFORM_DONE", {"trans_id": trans_id, "source": sn, "target": tn})
        return {"status": "success", "trans_id": trans_id}
    except Exception as e: conn.rollback(); raise HTTPException(status_code=400, detail=str(e))
    finally: conn.close()

@app.post("/api/inventory/transform/void/{trans_id}")
def void_transform(trans_id: str, background_tasks: BackgroundTasks):
    conn = sqlite3.connect(DB_FILE); cursor = conn.cursor()
    try:
        logs = cursor.execute("SELECT product_id, delta_qty, type, unit_price FROM inventory_logs WHERE order_id=?", (trans_id,)).fetchall()
        if not logs: raise Exception("找不到加工紀錄")
        for pid, delta, ltype, price in logs:
            old_q = cursor.execute("SELECT current_stock FROM products WHERE id=?", (pid,)).fetchone()[0]
            new_q = old_q - delta
            cursor.execute("UPDATE products SET current_stock=? WHERE id=?", (new_q, pid))
            cursor.execute("INSERT INTO inventory_logs (product_id, order_id, type, delta_qty, before_qty, after_qty, unit_price, reason) VALUES (?,?,'加工沖銷',?,?,?,?,?)",
                           (pid, trans_id, -delta, old_q, new_q, price, f"沖銷加工單 {trans_id}"))
        conn.commit(); background_tasks.add_task(notify_n8n, "TRANSFORM_VOIDED", {"trans_id": trans_id})
        return {"status": "success"}
    except Exception as e: conn.rollback(); raise HTTPException(status_code=400, detail=str(e))
    finally: conn.close()

@app.get("/api/orders")
def list_orders():
    conn = sqlite3.connect(DB_FILE); conn.row_factory = sqlite3.Row
    orders = [dict(r) for r in conn.execute("SELECT o.*, e.name as entity_name FROM orders o LEFT JOIN entities e ON o.entity_id = e.id ORDER BY o.created_at DESC").fetchall()]
    conn.close(); return orders

@app.get("/api/logs/{product_id}")
def get_logs(product_id: int):
    conn = sqlite3.connect(DB_FILE); conn.row_factory = sqlite3.Row
    logs = [dict(r) for r in conn.execute("SELECT l.*, e.name as entity_name FROM inventory_logs l LEFT JOIN entities e ON l.entity_id = e.id WHERE l.product_id = ? ORDER BY l.timestamp DESC", (product_id,)).fetchall()]
    conn.close(); return logs

@app.get("/api/entities")
def get_entities():
    conn = sqlite3.connect(DB_FILE); conn.row_factory = sqlite3.Row
    ents = [dict(r) for r in conn.execute("SELECT * FROM entities ORDER BY type, name").fetchall()]
    conn.close(); return ents

@app.post("/api/entities")
def add_entity(ent: EntityCreate):
    conn = sqlite3.connect(DB_FILE)
    conn.execute("INSERT INTO entities (name, type, contact_person, phone) VALUES (?,?,?,?)", (ent.name, ent.type, ent.contact_person, ent.phone))
    conn.commit(); conn.close(); return {"status": "success"}

@app.get("/api/export/inventory")
def export_inventory():
    conn = sqlite3.connect(DB_FILE); cursor = conn.cursor()
    rows = cursor.execute("SELECT sku, name, prod_type, category, origin, location, current_stock, base_unit, avg_cost, price FROM products").fetchall()
    output = io.StringIO(); output.write('\ufeff')
    writer = csv.writer(output); writer.writerow(['貨號', '品名', '性質', '茶種', '產地', '位址', '庫存', '單位', '成本', '售價'])
    writer.writerows(rows); return StreamingResponse(iter([output.getvalue()]), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=TeaInventory.csv"})

# --- 5. 前端 HTML ---
@app.get("/", response_class=HTMLResponse)
async def index():
    return """
<!DOCTYPE html>
<html lang="zh-TW">
<head>
    <meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>茶葉進銷存 Pro v2.7 Master</title>
    <script src="https://cdn.tailwindcss.com"></script>
    <script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
    <style>
        @import url('https://fonts.googleapis.com/css2?family=Noto+Sans+TC:wght@400;700;900&display=swap');
        body { font-family: 'Noto Sans TC', sans-serif; background-color: #f8fafc; }
        .card-shadow { box-shadow: 0 10px 25px -5px rgba(0, 0, 0, 0.05); }
        .custom-scrollbar::-webkit-scrollbar { width: 4px; }
        .custom-scrollbar::-webkit-scrollbar-thumb { background-color: #cbd5e1; border-radius: 10px; }
        .tab-active { background-color: #059669; color: white; box-shadow: 0 4px 6px -1px rgba(0,0,0,0.1); }
        @media print { body * { visibility: hidden !important; } #print-section, #print-section * { visibility: visible !important; } #print-section { display: block !important; position: absolute; left: 0; top: 0; width: 100%; padding: 20px; } .no-print { display: none !important; } }
    </style>
</head>
<body class="p-4 md:p-8 text-slate-800">
    <div id="print-section" class="hidden">
        <h1 id="print-order-id" class="text-2xl font-black mb-4"></h1>
        <div id="print-entity-name" class="font-bold mb-4"></div>
        <table class="w-full border-t-2 border-black"><thead class="border-b"><tr><th>貨架</th><th>品名</th><th class="text-right">數量</th><th class="text-right">小計</th></tr></thead><tbody id="print-items-body"></tbody></table>
        <div id="print-total" class="text-right font-black mt-4"></div>
    </div>

    <div class="max-w-7xl mx-auto no-print">
        <header class="flex flex-col lg:flex-row justify-between items-center mb-8 border-b-2 border-green-600 pb-6 gap-4">
            <h1 class="text-3xl font-black text-green-900 tracking-tighter italic">🍃 茶葉進銷存 <span class="text-xs font-normal text-slate-400 not-italic">v2.7 Master</span></h1>
            <div class="flex flex-wrap items-center justify-center gap-2">
                <input type="text" id="search-input" oninput="handleSearch(event)" placeholder="搜尋品名..." class="border rounded-2xl px-4 py-2 text-sm shadow-inner">
                <button onclick="openNewOrderModal()" class="bg-indigo-600 text-white px-4 py-2 rounded-xl font-bold hover:bg-indigo-700 transition shadow-md">＋ 開單</button>
                <button onclick="showModal('history-modal')" class="bg-white px-4 py-2 rounded-xl border font-bold hover:bg-slate-50 transition">📑 歷史</button>
                <button onclick="openTransformModal()" class="bg-blue-500 text-white px-4 py-2 rounded-xl font-bold shadow-md hover:bg-blue-600 transition">🧪 加工</button>
                <button onclick="showModal('report-modal')" class="bg-amber-500 text-white px-4 py-2 rounded-xl font-bold shadow-md hover:bg-amber-600 transition">📊 分析</button>
                <button onclick="showModal('entity-modal')" class="bg-white text-indigo-600 px-4 py-2 rounded-xl border font-bold hover:bg-indigo-50 transition">👥 對象</button>
                <button onclick="openAddProductModal()" class="bg-green-600 text-white px-4 py-2 rounded-xl font-bold shadow-md hover:bg-green-700 transition">＋ 品項</button>
                <button onclick="showModal('settings-modal')" class="bg-slate-800 text-white px-4 py-2 rounded-xl font-bold shadow-md hover:bg-black transition">⚙️</button>
            </div>
        </header>

        <!-- --- 重點新增：分類標籤切換區 --- -->
        <div class="flex justify-center md:justify-start gap-2 mb-6">
            <button id="filter-all" onclick="filterByType('all')" class="px-6 py-2 rounded-2xl text-sm font-black transition tab-active">全部品項</button>
            <button id="filter-raw" onclick="filterByType('原料')" class="px-6 py-2 rounded-2xl text-sm font-black transition bg-white text-slate-500 border border-slate-200 hover:bg-slate-50">🌿 原料散茶</button>
            <button id="filter-prod" onclick="filterByType('成品')" class="px-6 py-2 rounded-2xl text-sm font-black transition bg-white text-slate-500 border border-slate-200 hover:bg-slate-50">📦 分裝成品</button>
        </div>

        <div class="grid grid-cols-1 md:grid-cols-3 gap-6 mb-8 text-center">
            <div class="bg-white p-6 rounded-2xl card-shadow border-l-8 border-indigo-500"><p class="text-[10px] text-slate-400 font-black uppercase">庫存總資產</p><p class="text-2xl font-black" id="stat-total-value">$0</p></div>
            <div class="bg-white p-6 rounded-2xl card-shadow border-l-8 border-green-200"><p class="text-[10px] text-slate-400 font-black uppercase">品項總數</p><p class="text-2xl font-black" id="stat-total-items">0</p></div>
            <div class="bg-white p-6 rounded-2xl card-shadow border-l-8 border-red-500"><p class="text-[10px] text-slate-400 font-black uppercase text-red-400">低庫存預警</p><p class="text-2xl font-black text-red-600" id="stat-low-stock">0</p></div>
        </div>
        <div id="product-list" class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-6"></div>
    </div>

    <!-- Modals -->
    <div id="settings-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 no-print"><div class="bg-white rounded-3xl p-8 w-full max-w-md shadow-2xl">
        <h2 class="text-xl font-black mb-4">⚙️ 系統設定</h2>
        <label class="text-xs font-bold text-indigo-600">n8n Webhook URL</label>
        <input type="text" id="setting-webhook-url" class="w-full border p-2 rounded-xl text-xs font-mono mb-4">
        <div class="flex justify-end gap-2"><button onclick="closeModal('settings-modal')" class="text-slate-400">取消</button><button onclick="saveSettings()" class="bg-indigo-600 text-white px-6 py-2 rounded-xl font-bold">儲存</button></div>
    </div></div>

    <div id="add-product-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 no-print"><div class="bg-white rounded-3xl p-8 w-full max-w-lg shadow-2xl overflow-y-auto max-h-[90vh]">
        <h2 id="product-modal-title" class="text-xl font-black mb-4 border-b pb-2">品項管理</h2>
        <form id="add-product-form" onsubmit="handleAddProduct(event)" class="grid grid-cols-2 gap-4 text-sm font-bold">
            <input type="hidden" id="edit-id">
            <div class="col-span-2"><label>性質</label><select id="new-prod-type" class="w-full border p-2 rounded-lg bg-slate-50"><option value="成品">成品</option><option value="原料">原料</option></select></div>
            <div class="col-span-2"><label>品名</label><input type="text" id="new-name" required class="w-full border p-2 rounded-lg"></div>
            <div><label>貨號 SKU</label><input type="text" id="new-sku" required class="w-full border p-2 rounded-lg font-mono"></div>
            <div><label>年份</label><input type="number" id="new-vintage" value="2026" class="w-full border p-2 rounded-lg"></div>
            <div><label>茶種</label><select id="new-category" class="w-full border p-2 rounded-lg"><option>烏龍茶</option><option>普洱茶</option><option>紅茶</option><option>綠茶</option><option>其他</option></select></div>
            <div><label>產地</label><select id="new-origin" class="w-full border p-2 rounded-lg"><option>阿里山</option><option>雲南</option><option>梨山</option><option>杉林溪</option><option>其他</option></select></div>
            <div><label>單位</label><select id="new-unit" class="w-full border p-2 rounded-lg"><option value="斤">斤</option><option value="餅">餅</option><option value="磚">磚</option><option value="kg">kg</option><option value="g">g</option></select></div>
            <div><label>售價</label><input type="number" id="new-price" value="0" class="w-full border p-2 rounded-lg text-indigo-600"></div>
            <div><label>貨位 (A01)</label><div class="flex gap-1"><select id="shelf-row" class="border p-2 rounded-lg flex-1 bg-blue-50"></select><select id="shelf-slot" class="border p-2 rounded-lg flex-1 bg-blue-50"></select></div></div>
            <div><label>預警水位</label><input type="number" id="new-safe-stock" value="10" class="w-full border p-2 rounded-lg text-red-600"></div>
            <div class="col-span-2 flex justify-end gap-2 mt-4"><button type="button" onclick="closeModal('add-product-modal')" class="text-slate-400">取消</button><button type="submit" class="bg-green-600 text-white px-8 py-2 rounded-xl font-black">確認存檔</button></div>
        </form>
    </div></div>

    <div id="entity-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 no-print"><div class="bg-white rounded-3xl p-8 w-full max-w-4xl shadow-2xl flex flex-col max-h-[85vh]">
        <div class="flex justify-between mb-4 border-b pb-2"><h2 class="text-xl font-black">👥 對象管理</h2><button onclick="closeModal('entity-modal')">✕</button></div>
        <div class="grid grid-cols-1 lg:grid-cols-3 gap-6 overflow-hidden">
            <div class="bg-slate-50 p-4 rounded-2xl border">
                <h3 class="font-black mb-3">新增對象</h3>
                <form onsubmit="handleEntityAdd(event)" class="space-y-3 text-xs font-bold">
                    <select id="ent-type" class="w-full border p-2 rounded-lg bg-white"><option value="SUPPLIER">供應商</option><option value="CUSTOMER">客戶</option></select>
                    <input type="text" id="ent-name" required placeholder="名稱" class="w-full border p-2 rounded-lg">
                    <input type="text" id="ent-contact" placeholder="聯絡人" class="w-full border p-2 rounded-lg">
                    <input type="text" id="ent-phone" placeholder="電話" class="w-full border p-2 rounded-lg">
                    <button type="submit" class="w-full bg-indigo-600 text-white py-2 rounded-lg shadow-sm font-black">確認建立</button>
                </form>
            </div>
            <div class="lg:col-span-2 overflow-y-auto custom-scrollbar"><table class="w-full text-left text-xs"><thead class="sticky top-0 bg-white border-b"><tr><th class="py-2">類型</th><th>名稱</th><th>聯絡人</th><th>電話</th></tr></thead><tbody id="entity-table-body"></tbody></table></div>
        </div>
    </div></div>

    <div id="history-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 no-print"><div class="bg-white rounded-3xl p-8 w-full max-w-5xl shadow-2xl flex flex-col max-h-[85vh]">
        <div class="flex justify-between mb-4 border-b pb-2"><h2 class="text-xl font-black italic">📑 歷史單據管理</h2><button onclick="closeModal('history-modal')">✕</button></div>
        <div class="overflow-y-auto flex-1 custom-scrollbar"><table class="w-full text-left text-sm"><thead><tr class="border-b bg-slate-50 text-slate-400 uppercase tracking-widest"><th class="py-3 px-2">日期</th><th>單號</th><th>類型</th><th>對象</th><th class="text-right">總額</th><th>狀態</th><th class="text-center">操作</th></tr></thead><tbody id="history-table-body"></tbody></table></div>
    </div></div>

    <div id="order-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 no-print"><div class="bg-white rounded-3xl p-8 w-full max-w-4xl shadow-2xl flex flex-col max-h-[90vh]">
        <h2 id="order-modal-title" class="text-xl font-black italic mb-4">📦 開立單據</h2>
        <div class="grid grid-cols-1 lg:grid-cols-12 gap-6 overflow-hidden">
            <div class="lg:col-span-4 space-y-4">
                <div><label class="text-xs font-black">類型</label><select id="order-type" class="w-full border p-2 rounded-lg font-bold bg-slate-50" onchange="refreshOrderEntities()"><option value="OUT">銷貨 (出庫)</option><option value="IN">進貨 (入庫)</option></select></div>
                <div><label class="text-xs font-black text-indigo-400">對象</label><select id="order-entity" class="w-full border p-2 rounded-lg font-bold"></select></div>
                <div><label class="text-xs font-black">品項選取</label><select id="order-product-select" class="w-full border p-2 rounded-lg mb-2 shadow-sm"></select><button onclick="addToCart()" class="w-full bg-indigo-50 text-indigo-600 py-2 rounded-lg font-black hover:bg-indigo-600 hover:text-white transition">+ 加入清單</button></div>
            </div>
            <div class="lg:col-span-8 flex flex-col bg-slate-50 rounded-2xl p-4 shadow-inner overflow-hidden border">
                <div id="cart-items" class="flex-1 overflow-y-auto space-y-2 custom-scrollbar"></div>
                <div class="mt-4 pt-4 border-t border-dashed border-white text-right"><span class="text-2xl font-black text-indigo-600 font-mono" id="cart-total">$0</span><div class="flex gap-2 mt-4"><button onclick="closeModal('order-modal')" class="text-slate-400 font-bold px-4">取消</button><button onclick="submitOrder()" class="flex-1 bg-green-600 text-white py-3 rounded-xl font-black shadow-lg">確認過帳</button></div></div>
            </div>
        </div>
    </div></div>

    <div id="transform-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 no-print"><div class="bg-white rounded-3xl p-8 w-full max-w-md shadow-2xl">
        <h2 class="text-xl font-black mb-4 text-blue-600">🧪 加工作業 (分裝)</h2>
        <form onsubmit="handleTransform(event)" class="space-y-4 text-sm font-bold">
            <div><label>來源原料</label><select id="trans-source-id" class="w-full border p-2 rounded-lg bg-orange-50" onchange="updateTransUnit('source')"></select></div>
            <div class="flex gap-2"><input type="number" id="trans-source-qty" step="0.01" placeholder="消耗量" class="w-full border p-2 rounded-lg"><span id="trans-source-unit" class="text-xs self-center text-slate-400"></span></div>
            <hr>
            <div><label>目標成品</label><select id="trans-target-id" class="w-full border p-2 rounded-lg bg-blue-50" onchange="updateTransUnit('target')"></select></div>
            <div class="flex gap-2"><input type="number" id="trans-target-qty" step="0.01" placeholder="產出量" class="w-full border p-2 rounded-lg"><span id="trans-target-unit" class="text-xs self-center text-slate-400"></span></div>
            <div class="flex gap-2 pt-4"><button type="button" onclick="closeModal('transform-modal')" class="flex-1 text-slate-400 font-bold">關閉</button><button type="submit" class="flex-1 bg-blue-600 text-white py-3 rounded-xl font-black shadow-lg">確認加工</button></div>
        </form>
    </div></div>

    <div id="report-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 no-print"><div class="bg-white rounded-3xl p-8 w-full max-w-4xl shadow-2xl flex flex-col max-h-[90vh] overflow-hidden border-t-8 border-amber-500">
        <div class="flex justify-between items-center mb-4 border-b pb-2"><h2 class="text-xl font-black text-amber-600">📊 庫存數據分析</h2><button onclick="closeModal('report-modal')" class="text-slate-400 text-3xl">&times;</button></div>
        <div class="grid grid-cols-1 md:grid-cols-2 gap-8 overflow-y-auto custom-scrollbar flex-1"><div class="h-64"><canvas id="distributionChart"></canvas></div><div class="bg-slate-50 p-4 rounded-xl space-y-2 overflow-y-auto max-h-64 border shadow-inner" id="profit-list"></div></div>
        <div class="mt-6 text-center"><a href="/api/export/inventory" class="inline-block bg-slate-800 text-white px-8 py-3 rounded-xl font-bold shadow-lg hover:bg-black transition">📥 下載完整庫存 CSV</a></div>
    </div></div>

    <div id="log-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 no-print"><div class="bg-white rounded-3xl shadow-2xl w-full max-w-6xl max-h-[85vh] overflow-hidden flex flex-col">
        <div class="p-6 border-b flex justify-between items-center bg-slate-50"><h2 id="log-modal-title" class="text-xl font-black italic">商品稽核日誌</h2><button onclick="closeModal('log-modal')" class="text-3xl text-slate-400">&times;</button></div>
        <div class="p-6 overflow-y-auto flex-1 custom-scrollbar"><table class="w-full text-left text-xs border-collapse"><thead><tr class="border-b bg-slate-100 text-slate-400"><th class="py-3 px-2">發生時間</th><th>類型</th><th>單號/ID</th><th>對象/原因</th><th class="text-right">變動數量</th><th class="text-right">結存庫存</th><th class="text-center">操作</th></tr></thead><tbody id="log-table-body"></tbody></table></div>
    </div></div>

    <script>
        let allProducts = []; let allEntities = []; let orderCart = []; let distChart = null; let currentFilter = 'all';

        async function init() { setupShelfSelectors(); await fetchEntities(); await fetchProducts(); await fetchSettings(); }

        function setupShelfSelectors() {
            const rowSel = document.getElementById('shelf-row'); const slotSel = document.getElementById('shelf-slot');
            if(!rowSel) return; rowSel.innerHTML = ""; slotSel.innerHTML = "";
            for(let i=0; i<26; i++){ const char = String.fromCharCode(65+i); rowSel.innerHTML += `<option value="${char}">${char} 排</option>`; }
            for(let i=1; i<=20; i++){ const num = i.toString().padStart(2, '0'); slotSel.innerHTML += `<option value="${num}">${num} 格</option>`; }
        }

        async function fetchSettings() { const res = await fetch('/api/settings'); const d = await res.json(); document.getElementById('setting-webhook-url').value = d.n8n_webhook_url; }
        async function saveSettings() { const url = document.getElementById('setting-webhook-url').value; await fetch('/api/settings', { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({n8n_webhook_url:url}) }); alert("設定已儲存！"); closeModal('settings-modal'); }

        async function fetchProducts() { const res = await fetch('/api/products'); allProducts = await res.json(); applyFilter(); renderProductSelects(); fetchStats(); }
        async function fetchEntities() {
            const res = await fetch('/api/entities'); allEntities = await res.json();
            document.getElementById('entity-table-body').innerHTML = allEntities.map(e => `<tr class="border-b hover:bg-slate-50 transition"><td class="py-3 px-2"><span class="${e.type==='SUPPLIER'?'text-orange-600 bg-orange-50':'text-blue-600 bg-blue-50'} px-2 py-1 rounded text-[9px] font-black">${e.type==='SUPPLIER'?'供應商':'客戶'}</span></td><td class="font-bold">${e.name}</td><td class="text-slate-500">${e.contact_person || '-'}</td><td class="font-mono text-slate-400">${e.phone || '-'}</td></tr>`).join('');
            refreshOrderEntities();
        }

        async function fetchStats() { 
            const res = await fetch('/api/stats'); const d = await res.json(); 
            document.getElementById('stat-total-value').innerText = `$${d.total_value.toLocaleString()}`;
            document.getElementById('stat-total-items').innerText = d.total_items;
            document.getElementById('stat-low-stock').innerText = d.low_stock_count;
            if(!document.getElementById('report-modal').classList.contains('hidden')) updateCharts(d);
        }

        // --- 重點功能：過濾篩選邏輯 ---
        function filterByType(type) {
            currentFilter = type;
            const btnMap = { 'all': 'filter-all', '原料': 'filter-raw', '成品': 'filter-prod' };
            Object.keys(btnMap).forEach(key => {
                const btn = document.getElementById(btnMap[key]);
                if (key === type) {
                    btn.className = "px-6 py-2 rounded-2xl text-sm font-black transition tab-active";
                } else {
                    btn.className = "px-6 py-2 rounded-2xl text-sm font-black transition bg-white text-slate-500 border border-slate-200 hover:bg-slate-50";
                }
            });
            applyFilter();
        }

        function applyFilter() {
            let filtered = allProducts;
            if (currentFilter !== 'all') {
                filtered = allProducts.filter(p => p.prod_type === currentFilter);
            }
            renderProducts(filtered);
        }

        function renderProducts(prods) {
            const container = document.getElementById('product-list');
            if (prods.length === 0) {
                container.innerHTML = `<div class="col-span-full py-12 text-center text-slate-300 font-bold italic">此分類目前無資料</div>`;
                return;
            }
            container.innerHTML = prods.map(p => {
                const low = p.current_stock <= p.safe_stock;
                return `<div class="bg-white rounded-2xl shadow-xl p-6 border-t-[6px] ${low ? 'border-red-500' : 'border-green-600'} transition-all hover:scale-[1.01] group">
                    <div class="flex justify-between items-start mb-2">
                        <div><span class="bg-slate-100 text-slate-500 px-2 py-0.5 rounded text-[9px] font-black mr-1">#${p.sku}</span><span class="bg-indigo-600 text-white px-2 py-0.5 rounded text-[9px] font-black uppercase">${p.location || 'N/A'}</span>
                        <h3 class="text-lg font-black text-slate-800 mt-1 group-hover:text-indigo-600 transition">${p.name}</h3><p class="text-[9px] text-slate-400 font-bold">${p.category} · ${p.vintage}年 · ${p.origin}</p></div>
                        <div class="text-right"><p class="text-2xl font-black font-mono ${low?'text-red-600':'text-indigo-900'}">${p.current_stock.toLocaleString()}</p><p class="text-[9px] font-black text-slate-300 uppercase">${p.base_unit}</p></div>
                    </div>
                    <div class="flex gap-2 border-t pt-3 mt-2"><button onclick="openEditModal(${p.id})" class="flex-1 text-[10px] font-black text-slate-400 hover:text-indigo-600 border border-transparent hover:border-indigo-100 rounded py-1 transition">編輯</button><button onclick="viewLogs(${p.id}, '${p.name}')" class="flex-1 text-[10px] font-black text-slate-400 hover:text-green-600 border border-transparent hover:border-green-100 rounded py-1 transition">日誌</button></div>
                </div>`;
            }).join('');
        }

        function updateCharts(data) {
            const ctx = document.getElementById('distributionChart')?.getContext('2d'); if (!ctx) return;
            if (distChart) distChart.destroy();
            distChart = new Chart(ctx, { type: 'doughnut', data: { labels: data.distribution.map(d => d.name), datasets: [{ data: data.distribution.map(d => d.value), backgroundColor: ['#6366f1','#10b981','#f59e0b','#ef4444','#8b5cf6'] }] }, options: { plugins: { legend: { position: 'bottom', labels: { font: { weight: 'bold' } } } }, maintainAspectRatio: false } });
            const sorted = [...allProducts].sort((a,b) => (b.current_stock * b.avg_cost) - (a.current_stock * a.avg_cost)).slice(0, 5);
            document.getElementById('profit-list').innerHTML = `<h3 class="font-black text-xs text-slate-400 mb-2 uppercase tracking-widest italic">資產權重排名 Top 5</h3>` + sorted.map(p => `<div class="bg-white p-3 rounded-xl border flex justify-between items-center text-xs font-bold shadow-sm"><p>${p.name}</p><p class="text-indigo-600 font-mono">$${(p.current_stock * p.avg_cost).toLocaleString()}</p></div>`).join('');
        }

        function openAddProductModal() { document.getElementById('edit-id').value = ''; document.getElementById('add-product-form').reset(); document.getElementById('product-modal-title').innerText = "✨ 新增茶品檔案"; showModal('add-product-modal'); }

        async function handleAddProduct(e) {
            e.preventDefault(); const id = document.getElementById('edit-id').value;
            const loc = document.getElementById('shelf-row').value + document.getElementById('shelf-slot').value;
            const data = { sku: document.getElementById('new-sku').value, name: document.getElementById('new-name').value, category: document.getElementById('new-category').value, origin: document.getElementById('new-origin').value, vintage: parseInt(document.getElementById('new-vintage').value), base_unit: document.getElementById('new-unit').value, price: parseFloat(document.getElementById('new-price').value), location: loc, safe_stock: parseFloat(document.getElementById('new-safe-stock').value), prod_type: document.getElementById('new-prod-type').value };
            const res = await fetch(id ? `/api/products/${id}` : '/api/products', { method: id ? 'PUT' : 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data) });
            if (res.ok) { fetchProducts(); closeModal('add-product-modal'); } else { alert("失敗：SKU 重複或伺服器錯誤"); }
        }

        function openEditModal(id) {
            const p = allProducts.find(x => x.id == id);
            document.getElementById('edit-id').value = p.id; document.getElementById('new-name').value = p.name;
            document.getElementById('new-sku').value = p.sku; document.getElementById('new-unit').value = p.base_unit;
            document.getElementById('new-price').value = p.price; document.getElementById('new-safe-stock').value = p.safe_stock;
            document.getElementById('new-prod-type').value = p.prod_type; document.getElementById('new-category').value = p.category;
            document.getElementById('new-origin').value = p.origin; document.getElementById('new-vintage').value = p.vintage;
            if(p.location && p.location.length >= 3) { document.getElementById('shelf-row').value = p.location.substring(0, 1); document.getElementById('shelf-slot').value = p.location.substring(1); }
            document.getElementById('product-modal-title').innerText = "✏️ 編輯茶品資料"; showModal('add-product-modal');
        }

        async function refreshOrderHistory() {
            const res = await fetch('/api/orders'); const d = await res.json();
            document.getElementById('history-table-body').innerHTML = d.map(o => `
                <tr class="border-b hover:bg-slate-50 transition"><td class="py-4 px-2 font-mono text-[9px] text-slate-400">${new Date(o.created_at).toLocaleString()}</td>
                <td class="font-mono text-indigo-600 font-black">${o.id}</td><td><span class="px-2 py-0.5 rounded text-[9px] font-black border ${o.type==='IN'?'bg-orange-50 text-orange-600 border-orange-100':'bg-blue-50 text-blue-600 border-blue-100'}">${o.type==='IN'?'進':'銷'}</span></td>
                <td class="font-bold text-xs">${o.entity_name || '-'}</td><td class="text-right font-black font-mono text-indigo-700">$${o.total_amount.toLocaleString()}</td>
                <td><span class="text-[9px] font-black ${o.status==='ACTIVE'?'text-green-500':'text-red-400 line-through opacity-50'} uppercase">${o.status}</span></td>
                <td class="text-center"><button onclick="printOrder('${o.id}')" title="列印 PDF">🖨️</button>${o.status==='ACTIVE'?`<button onclick="voidOrder('${o.id}')" class="text-red-400 text-[10px] font-black border border-red-200 px-1 rounded ml-1 hover:bg-red-500 hover:text-white transition">作廢</button>`:''}</td></tr>`).join('');
        }

        async function voidOrder(id) { if(confirm(`確定作廢單據 ${id}？庫存將會自動沖回。`)) { const res = await fetch(`/api/orders/${id}/void`, {method:'POST'}); if(res.ok) { refreshOrderHistory(); fetchProducts(); } } }

        function refreshOrderEntities() {
            const type = document.getElementById('order-type').value; const target = type==='IN'?'SUPPLIER':'CUSTOMER';
            const sel = document.getElementById('order-entity'); sel.innerHTML = allEntities.filter(e => e.type===target).map(e => `<option value="${e.id}">${e.name}</option>`).join('') || '<option value="">請先建立對象</option>';
        }

        function renderProductSelects() {
            document.getElementById('order-product-select').innerHTML = '<option value="">選擇品項...</option>' + allProducts.map(p => `<option value="${p.id}">${p.sku} - ${p.name} (存:${p.current_stock})</option>`).join('');
            document.getElementById('trans-source-id').innerHTML = '<option value="">來源原料...</option>' + allProducts.filter(p => p.prod_type==='原料').map(p => `<option value="${p.id}" data-unit="${p.base_unit}">${p.name}</option>`).join('');
            document.getElementById('trans-target-id').innerHTML = '<option value="">目標成品...</option>' + allProducts.filter(p => p.prod_type==='成品').map(p => `<option value="${p.id}" data-unit="${p.base_unit}">${p.name}</option>`).join('');
        }

        function addToCart() {
            const pid = document.getElementById('order-product-select').value; if(!pid) return;
            const p = allProducts.find(x => x.id == pid);
            orderCart.push({ product_id: p.id, name: p.name, sku: p.sku, unit: p.base_unit, qty: 1, unit_price: p.price || 0 }); renderCart();
        }

        function renderCart() {
            let total = 0; document.getElementById('cart-items').innerHTML = orderCart.map(i => { total += i.qty*i.unit_price; return `<div class="bg-white p-3 rounded-xl flex items-center gap-3 border shadow-sm"><div class="flex-1 font-bold text-xs"><p class="text-slate-700">${i.name}</p></div><input type="number" step="0.01" value="${i.qty}" onchange="updateCart(${i.product_id},'qty',this.value)" class="w-16 border rounded p-1 text-center font-mono"><input type="number" step="0.01" value="${i.unit_price}" onchange="updateCart(${i.product_id},'unit_price',this.value)" class="w-20 border rounded p-1 text-right font-black font-mono"><button onclick="orderCart=orderCart.filter(x=>x.product_id!=${i.product_id});renderCart();" class="text-red-400 hover:text-red-600 transition">✕</button></div>`; }).join('') || '<div class="text-center opacity-20 italic py-10">單據明細空白</div>';
            document.getElementById('cart-total').innerText = `$${total.toLocaleString()}`;
        }

        function updateCart(id, f, v) { const i = orderCart.find(x => x.product_id == id); if(i) i[f] = parseFloat(v); renderCart(); }
        async function submitOrder() { if(orderCart.length===0) return; const res = await fetch('/api/orders', { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({ type: document.getElementById('order-type').value, entity_id: parseInt(document.getElementById('order-entity').value), items: orderCart }) }); if(res.ok) { alert("單據過帳成功！"); orderCart=[]; closeModal('order-modal'); fetchProducts(); } }

        async function handleTransform(e) { e.preventDefault(); const data = { source_id: parseInt(document.getElementById('trans-source-id').value), target_id: parseInt(document.getElementById('trans-target-id').value), source_qty: parseFloat(document.getElementById('trans-source-qty').value), target_qty: parseFloat(document.getElementById('trans-target-qty').value), reason: "加工分裝作業" }; const res = await fetch('/api/inventory/transform', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data) }); if (res.ok) { alert("加工成功！庫存已異動。"); closeModal('transform-modal'); fetchProducts(); } }
        function updateTransUnit(t) { const s = document.getElementById(`trans-${t}-id`); document.getElementById(`trans-${t}-unit`).innerText = s.options[s.selectedIndex]?.dataset.unit || ''; }

        async function handleEntityAdd(e) { e.preventDefault(); const data = { type: document.getElementById('ent-type').value, name: document.getElementById('ent-name').value, contact_person: document.getElementById('ent-contact').value, phone: document.getElementById('ent-phone').value }; const res = await fetch('/api/entities', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data) }); if(res.ok) { fetchEntities(); e.target.reset(); alert("建立成功"); } }

        async function viewLogs(id, name) {
            const res = await fetch(`/api/logs/${id}`); const logs = await res.json();
            document.getElementById('log-modal-title').innerText = `${name} - 庫存異動審核紀錄`;
            document.getElementById('log-table-body').innerHTML = logs.map(l => `
                <tr class="border-b hover:bg-slate-50 transition"><td class="py-3 px-2 font-mono text-[8px] text-slate-400">${new Date(l.timestamp).toLocaleString()}</td>
                <td><span class="px-2 py-0.5 rounded text-[8px] font-black border uppercase ${l.type.includes('加工')?'bg-blue-50 text-blue-600 border-blue-100':'bg-indigo-50 text-indigo-600 border-indigo-100'}">${l.type}</span></td>
                <td class="font-mono text-[8px] text-slate-400 font-bold">${l.order_id || '--'}</td><td class="text-[10px] font-bold text-slate-700">${l.entity_name || l.reason || '-'}</td>
                <td class="text-right font-black font-mono ${l.delta_qty > 0 ? 'text-green-600' : 'text-red-600'}">${l.delta_qty > 0 ? '+' : ''}${l.delta_qty}</td><td class="text-right text-slate-400 font-mono">${l.after_qty}</td>
                <td class="text-center">${l.order_id && l.order_id.startsWith('TR') && l.type !== '加工沖銷' ? `<button onclick="voidTrans('${l.order_id}')" class="bg-red-50 text-red-500 border border-red-200 px-1 rounded text-[8px] font-black hover:bg-red-500 hover:text-white transition">作廢加工</button>` : ''}</td></tr>`).join('');
            showModal('log-modal');
        }

        async function voidTrans(transId) { if(confirm(`確定要沖銷此加工作業 ${transId}? 系統將回滾原料與成品數量。`)) { const res = await fetch(`/api/inventory/transform/void/${transId}`, {method:'POST'}); if(res.ok) { alert("加工沖銷成功！"); fetchProducts(); closeModal('log-modal'); } } }

        function showModal(id) { document.getElementById(id).classList.remove('hidden'); if(id==='history-modal') refreshOrderHistory(); if(id==='report-modal') fetchStats(); }
        function closeModal(id) { document.getElementById(id).classList.add('hidden'); }
        function openNewOrderModal() { orderCart = []; renderCart(); showModal('order-modal'); }
        function openTransformModal() { renderProductSelects(); showModal('transform-modal'); }
        function handleSearch(e) { const q = e.target.value.toLowerCase(); renderProducts(allProducts.filter(p => p.name.toLowerCase().includes(q) || p.sku.toLowerCase().includes(q))); }
        
        async function printOrder(orderId) {
            const res = await fetch(`/api/orders/${orderId}`); const d = await res.json();
            const o = d.order; const items = d.items;
            document.getElementById('print-order-id').innerText = "單據號碼：" + o.id;
            document.getElementById('print-date').innerText = "日期：" + new Date().toLocaleDateString();
            document.getElementById('print-entity-name').innerText = "往來對象：" + (o.entity_name || '散客');
            document.getElementById('print-order-type').innerText = "單據類型：" + (o.type === 'IN' ? '進貨單' : '銷貨單');
            document.getElementById('print-order-status').innerText = o.status === 'VOIDED' ? '[ 已作廢 ]' : '';
            document.getElementById('print-items-body').innerHTML = items.map(i => `<tr><td class="border p-2 font-mono">${i.shelf_location || '--'}</td><td class="border p-2 font-bold">${i.product_name}</td><td class="border p-2 text-right font-mono">${i.qty}</td><td class="border p-2 text-right font-mono">$${(i.qty * i.unit_price).toFixed(1)}</td></tr>`).join('');
            document.getElementById('print-total').innerText = "總計金額：$" + o.total_amount.toLocaleString();
            window.print();
        }

        window.onload = init;
    </script>
</body>
</html>
"""

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)