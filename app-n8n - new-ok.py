import sqlite3
import json
import csv
import io
import requests  # 用於呼叫 n8n Webhook
from datetime import datetime
from typing import List, Optional
from fastapi import FastAPI, Request, HTTPException, BackgroundTasks
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel

# --- 1. 系統配置與初始化 ---
app = FastAPI(title="茶葉進銷存系統 (Master Pro)")
DB_FILE = "tea_inventory.db"

def init_db():
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    
    # 產品主檔 (location 儲存貨架位址)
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
        )
    ''')

    # 往來對象
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS entities (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            type TEXT, 
            contact_person TEXT,
            phone TEXT,
            address TEXT
        )
    ''')
    
    # 訂單主表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS orders (
            id TEXT PRIMARY KEY,
            type TEXT, 
            entity_id INTEGER,
            total_amount REAL,
            note TEXT,
            status TEXT DEFAULT 'ACTIVE',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (entity_id) REFERENCES entities (id)
        )
    ''')

    # 庫存異動日誌 (會計稽核核心)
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
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (product_id) REFERENCES products (id),
            FOREIGN KEY (entity_id) REFERENCES entities (id)
        )
    ''')

    # 系統設定表 (儲存 Webhook URL)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    ''')
    
    # 自動遷移檢查
    cursor.execute("PRAGMA table_info(entities)")
    e_cols = [c[1] for c in cursor.fetchall()]
    if 'address' not in e_cols: cursor.execute("ALTER TABLE entities ADD COLUMN address TEXT")

    conn.commit()
    conn.close()

init_db()

# --- 2. 資料模型 ---
class ProductUpdate(BaseModel):
    name: str; category: str; origin: str; vintage: int; safe_stock: float; prod_type: str; price: float; location: str

class ProductCreate(BaseModel):
    sku: str; name: str; category: str; origin: str; vintage: int; base_unit: str; price: float; location: str; safe_stock: float; prod_type: str

class EntityCreate(BaseModel):
    name: str; type: str; contact_person: Optional[str] = ""; phone: Optional[str] = ""; address: Optional[str] = ""

class OrderItem(BaseModel):
    product_id: int; qty: float; unit_price: float

class OrderCreate(BaseModel):
    type: str; entity_id: int; items: List[OrderItem]; note: Optional[str] = ""

class TransformRequest(BaseModel):
    source_id: int; target_id: int; source_qty: float; target_qty: float; reason: str

class SettingsUpdate(BaseModel):
    n8n_webhook_url: Optional[str] = ""

# --- 3. 後端邏輯核心 ---

def notify_n8n(event_name: str, payload: dict):
    """背景異步傳送資料給 n8n Webhook (含除錯訊息與異常處理)"""
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute("SELECT value FROM settings WHERE key = 'n8n_webhook_url'")
    row = cursor.fetchone()
    conn.close()
    
    if row and row[0]:
        webhook_url = row[0]
        try:
            current_time = datetime.now().strftime("%Y/%m/%d %H:%M:%S")
            data = {
                "event": event_name, 
                "timestamp": current_time, 
                "data": payload
            }
            
            print(f"🚀 [n8n] 正在傳送事件: {event_name}")
            # 設定 timeout 防止網路問題卡住執行緒
            response = requests.post(webhook_url, json=data, timeout=5)
            
            if response.status_code == 200:
                print(f"✅ [n8n] 傳送成功！")
            else:
                print(f"⚠️ [n8n] 傳送失敗，狀態碼: {response.status_code}")
                
        except Exception as e: 
            # 確保任何網路錯誤都不會讓主程式崩潰
            print(f"❌ [n8n] 連線異常 (系統仍正常運作): {str(e)}")
    else:
        print("⚠️ [n8n] 未設定 Webhook URL，略過通知。")

@app.get("/api/settings")
def get_settings():
    conn = sqlite3.connect(DB_FILE); cursor = conn.cursor()
    cursor.execute("SELECT value FROM settings WHERE key = 'n8n_webhook_url'")
    row = cursor.fetchone(); conn.close()
    return {"n8n_webhook_url": row[0] if row else ""}

@app.post("/api/settings")
def update_settings(sett: SettingsUpdate):
    conn = sqlite3.connect(DB_FILE); cursor = conn.cursor()
    cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('n8n_webhook_url', ?)", (sett.n8n_webhook_url,))
    conn.commit(); conn.close()
    return {"status": "success"}

@app.get("/api/stats")
def get_stats():
    conn = sqlite3.connect(DB_FILE); cursor = conn.cursor()
    cursor.execute("SELECT SUM(current_stock * avg_cost) FROM products")
    total_val = cursor.fetchone()[0] or 0
    cursor.execute("SELECT COUNT(*) FROM products"); total_items = cursor.fetchone()[0] or 0
    cursor.execute("SELECT COUNT(*) FROM products WHERE current_stock <= safe_stock"); low_stock = cursor.fetchone()[0] or 0
    cursor.execute("SELECT category, SUM(current_stock * avg_cost) FROM products GROUP BY category")
    dist = [{"name": r[0], "value": r[1]} for r in cursor.fetchall()]
    conn.close()
    return {"total_value": round(total_val, 1), "total_items": total_items, "low_stock_count": low_stock, "distribution": dist}

@app.get("/api/products")
def get_products():
    conn = sqlite3.connect(DB_FILE); conn.row_factory = sqlite3.Row
    prods = [dict(r) for r in conn.execute("SELECT * FROM products ORDER BY location ASC, id DESC").fetchall()]
    conn.close(); return prods

@app.post("/api/products")
def add_product(prod: ProductCreate, background_tasks: BackgroundTasks):
    conn = sqlite3.connect(DB_FILE)
    try:
        conn.execute("""INSERT INTO products (sku, name, category, origin, vintage, base_unit, price, location, safe_stock, prod_type)
                        VALUES (?,?,?,?,?,?,?,?,?,?)""", 
                     (prod.sku, prod.name, prod.category, prod.origin, prod.vintage, prod.base_unit, prod.price, prod.location, prod.safe_stock, prod.prod_type))
        conn.commit()
        background_tasks.add_task(notify_n8n, "PRODUCT_ADDED", {"sku": prod.sku, "name": prod.name})
        return {"status": "success"}
    except Exception: raise HTTPException(status_code=400, detail="SKU 重複")
    finally: conn.close()

@app.put("/api/products/{product_id}")
def update_product(product_id: int, prod: ProductUpdate):
    conn = sqlite3.connect(DB_FILE)
    conn.execute("UPDATE products SET name=?, category=?, origin=?, vintage=?, safe_stock=?, prod_type=?, price=?, location=? WHERE id=?", 
                 (prod.name, prod.category, prod.origin, prod.vintage, prod.safe_stock, prod.prod_type, prod.price, prod.location, product_id))
    conn.commit(); conn.close(); return {"status": "success"}

@app.delete("/api/products/{product_id}")
def delete_product(product_id: int):
    conn = sqlite3.connect(DB_FILE); cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM inventory_logs WHERE product_id = ?", (product_id,))
    if cursor.fetchone()[0] > 0: raise HTTPException(status_code=400, detail="已有交易紀錄不可刪除。")
    cursor.execute("DELETE FROM products WHERE id = ?", (product_id,))
    conn.commit(); conn.close(); return {"status": "success"}

@app.get("/api/orders")
def list_orders():
    conn = sqlite3.connect(DB_FILE); conn.row_factory = sqlite3.Row
    orders = [dict(r) for r in conn.execute("SELECT o.*, e.name as entity_name FROM orders o LEFT JOIN entities e ON o.entity_id = e.id ORDER BY o.created_at DESC").fetchall()]
    conn.close(); return orders

@app.get("/api/orders/{order_id}")
def get_order_details(order_id: str):
    conn = sqlite3.connect(DB_FILE); conn.row_factory = sqlite3.Row; cursor = conn.cursor()
    cursor.execute("SELECT o.*, e.name as entity_name, e.phone as entity_phone, e.address as entity_address FROM orders o LEFT JOIN entities e ON o.entity_id = e.id WHERE o.id = ?", (order_id,))
    order = cursor.fetchone()
    if not order: raise HTTPException(status_code=404, detail="單據不存在")
    cursor.execute("""
        SELECT ABS(l.delta_qty) as qty, l.unit_price, p.id as product_id, p.name as product_name, p.sku as product_sku, 
               p.base_unit, p.vintage, p.origin, p.location as shelf_location
        FROM inventory_logs l
        JOIN products p ON l.product_id = p.id
        WHERE l.order_id = ? AND l.type IN ('IN', 'OUT')
    """, (order_id,))
    items = [dict(r) for r in cursor.fetchall()]
    conn.close(); return {"order": dict(order), "items": items}

@app.post("/api/orders")
def create_order(order: OrderCreate, background_tasks: BackgroundTasks):
    conn = sqlite3.connect(DB_FILE); cursor = conn.cursor()
    try:
        prefix = "SO" if order.type == "OUT" else "PO"
        order_no = f"{prefix}{datetime.now().strftime('%Y%m%d%H%M%S')}"
        total_amt = sum(item.qty * item.unit_price for item in order.items)
        cursor.execute("INSERT INTO orders (id, type, entity_id, total_amount, note) VALUES (?,?,?,?,?)", (order_no, order.type, order.entity_id, total_amt, order.note))
        for item in order.items:
            cursor.execute("SELECT current_stock, avg_cost FROM products WHERE id = ?", (item.product_id,))
            old_qty, old_avg_cost = cursor.fetchone()
            new_qty = old_qty + (item.qty if order.type == 'IN' else -item.qty)
            new_avg_cost = old_avg_cost
            if order.type == 'IN' and new_qty > 0:
                new_avg_cost = ((old_qty * old_avg_cost) + (item.qty * item.unit_price)) / new_qty
            cursor.execute("UPDATE products SET current_stock = ?, avg_cost = ? WHERE id = ?", (new_qty, new_avg_cost, item.product_id))
            cursor.execute("INSERT INTO inventory_logs (product_id, entity_id, order_id, type, delta_qty, before_qty, after_qty, unit_price, reason) VALUES (?,?,?,?,?,?,?,?,?)",
                           (item.product_id, order.entity_id, order_no, order.type, item.qty if order.type == 'IN' else -item.qty, old_qty, new_qty, item.unit_price, order.note))
        conn.commit()
        background_tasks.add_task(notify_n8n, "ORDER_CREATED", {"order_id": order_no, "total": total_amt, "type": order.type})
        return {"status": "success", "order_no": order_no}
    except Exception as e: conn.rollback(); raise HTTPException(status_code=400, detail=str(e))
    finally: conn.close()

@app.put("/api/orders/{order_id}")
def update_existing_order(order_id: str, order_data: OrderCreate, background_tasks: BackgroundTasks):
    conn = sqlite3.connect(DB_FILE); cursor = conn.cursor()
    try:
        cursor.execute("SELECT status FROM orders WHERE id = ?", (order_id,))
        if cursor.fetchone()[0] == 'VOIDED': raise Exception("單據已作廢無法修改")
        
        # 1. 回滾庫存 (Functional Closure)
        cursor.execute("SELECT product_id, delta_qty FROM inventory_logs WHERE order_id = ? AND type IN ('IN', 'OUT')", (order_id,))
        for pid, delta in cursor.fetchall():
            cursor.execute("UPDATE products SET current_stock = current_stock - ? WHERE id = ?", (delta, pid))
        
        # 2. 刪除舊日誌
        cursor.execute("DELETE FROM inventory_logs WHERE order_id = ? AND type IN ('IN', 'OUT')", (order_id,))
        
        # 3. 寫入新資料
        new_total = sum(i.qty * i.unit_price for i in order_data.items)
        cursor.execute("UPDATE orders SET entity_id = ?, total_amount = ?, note = ? WHERE id = ?", (order_data.entity_id, new_total, order_data.note, order_id))
        for item in order_data.items:
            cursor.execute("SELECT current_stock, avg_cost FROM products WHERE id = ?", (item.product_id,))
            res = cursor.fetchone()
            new_qty = res[0] + (item.qty if order_data.type == 'IN' else -item.qty)
            cursor.execute("UPDATE products SET current_stock = ? WHERE id = ?", (new_qty, item.product_id))
            cursor.execute("INSERT INTO inventory_logs (product_id, entity_id, order_id, type, delta_qty, before_qty, after_qty, unit_price, reason) VALUES (?,?,?,?,?,?,?,?,?)",
                           (item.product_id, order_data.entity_id, order_id, order_data.type, item.qty if order_data.type == 'IN' else -item.qty, res[0], new_qty, item.unit_price, order_data.note))
        conn.commit()
        background_tasks.add_task(notify_n8n, "ORDER_UPDATED", {"order_id": order_id, "total": new_total})
        return {"status": "success"}
    except Exception as e: conn.rollback(); raise HTTPException(status_code=400, detail=str(e))
    finally: conn.close()

@app.post("/api/orders/{order_id}/void")
def void_order(order_id: str, background_tasks: BackgroundTasks):
    conn = sqlite3.connect(DB_FILE); cursor = conn.cursor()
    try:
        cursor.execute("SELECT status, total_amount FROM orders WHERE id = ?", (order_id,))
        row = cursor.fetchone()
        if not row: raise Exception("單據不存在")
        status, total_amt = row
        
        if status == 'VOIDED': raise Exception("已作廢")
        cursor.execute("SELECT product_id, delta_qty, unit_price, entity_id FROM inventory_logs WHERE order_id = ?", (order_id,))
        items = cursor.fetchall()
        for pid, delta, price, eid in items:
            cursor.execute("SELECT current_stock FROM products WHERE id = ?", (pid,))
            old_q = cursor.fetchone()[0]
            new_q = old_q - delta
            cursor.execute("UPDATE products SET current_stock = ? WHERE id = ?", (new_q, pid))
            # 產生沖銷日誌
            cursor.execute("INSERT INTO inventory_logs (product_id, entity_id, order_id, type, delta_qty, before_qty, after_qty, unit_price, reason) VALUES (?,?,?,?,?,?,?,?,?)",
                           (pid, eid, order_id, 'VOID', -delta, old_q, new_q, price, f"單據 {order_id} 沖銷"))
        cursor.execute("UPDATE orders SET status = 'VOIDED' WHERE id = ?", (order_id,))
        conn.commit()
        background_tasks.add_task(notify_n8n, "ORDER_VOIDED", {"order_id": order_id, "total": total_amt})
        return {"status": "success"}
    except Exception as e: conn.rollback(); raise HTTPException(status_code=400, detail=str(e))
    finally: conn.close()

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
    conn.execute("INSERT INTO entities (name, type, contact_person, phone, address) VALUES (?,?,?,?,?)", (ent.name, ent.type, ent.contact_person, ent.phone, ent.address))
    conn.commit(); conn.close(); return {"status": "success"}

@app.post("/api/inventory/transform")
def transform_inventory(req: TransformRequest):
    conn = sqlite3.connect(DB_FILE); cursor = conn.cursor()
    try:
        cursor.execute("SELECT current_stock, avg_cost, name FROM products WHERE id = ?", (req.source_id,))
        sq, sc, sn = cursor.fetchone()
        if sq < req.source_qty: raise Exception("原料不足")
        cursor.execute("SELECT current_stock, avg_cost, name FROM products WHERE id = ?", (req.target_id,))
        tq, tc, tn = cursor.fetchone()
        total_v = req.source_qty * sc
        ntq = tq + req.target_qty
        ntc = ((tq * tc) + total_v) / ntq if ntq > 0 else tc
        cursor.execute("UPDATE products SET current_stock = ? WHERE id = ?", (sq - req.source_qty, req.source_id))
        cursor.execute("UPDATE products SET current_stock = ?, avg_cost = ? WHERE id = ?", (ntq, ntc, req.target_id))
        cursor.execute("INSERT INTO inventory_logs (product_id, type, delta_qty, before_qty, after_qty, unit_price, reason) VALUES (?, '加工消耗', ?, ?, ?, ?, ?)", (req.source_id, -req.source_qty, sq, sq-req.source_qty, sc, f"分裝至 {tn}"))
        cursor.execute("INSERT INTO inventory_logs (product_id, type, delta_qty, before_qty, after_qty, unit_price, reason) VALUES (?, '加工產出', ?, ?, ?, ?, ?)", (req.target_id, req.target_qty, tq, ntq, total_v/req.target_qty, f"由 {sn} 分裝"))
        conn.commit(); return {"status": "success"}
    except Exception as e: conn.rollback(); raise HTTPException(status_code=400, detail=str(e))
    finally: conn.close()

@app.get("/api/export/inventory")
def export_inventory():
    conn = sqlite3.connect(DB_FILE); cursor = conn.cursor()
    cursor.execute("SELECT sku, name, prod_type, category, origin, location, current_stock, base_unit, avg_cost, price, (current_stock * avg_cost) FROM products")
    rows = cursor.fetchall()
    output = io.StringIO(); output.write('\ufeff')
    writer = csv.writer(output)
    writer.writerow(['貨號', '品名', '性質', '茶種', '產地', '位址', '庫存', '單位', '成本', '售價', '資產'])
    writer.writerows(rows)
    return StreamingResponse(iter([output.getvalue()]), media_type="text/csv", headers={"Content-Disposition": f"attachment; filename=Stock.csv"})

# --- 4. 前端介面 ---

@app.get("/", response_class=HTMLResponse)
async def index():
    return """
<!DOCTYPE html>
<html lang="zh-TW">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>茶葉進銷存 Pro v2.3 Master</title>
    <script src="https://cdn.tailwindcss.com"></script>
    <script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
    <style>
        @import url('https://fonts.googleapis.com/css2?family=Noto+Sans+TC:wght@300;400;700;900&display=swap');
        body { font-family: 'Noto Sans TC', sans-serif; background-color: #f1f5f9; }
        .card-shadow { box-shadow: 0 10px 25px -5px rgba(0, 0, 0, 0.05); }
        .custom-scrollbar::-webkit-scrollbar { width: 4px; }
        .custom-scrollbar::-webkit-scrollbar-thumb { background-color: #cbd5e1; border-radius: 10px; }
        @media print {
            body * { visibility: hidden !important; }
            #print-section, #print-section * { visibility: visible !important; }
            #print-section { display: block !important; position: absolute; left: 0; top: 0; width: 100%; padding: 20px; background: white !important; }
            .no-print { display: none !important; }
        }
    </style>
</head>
<body class="p-4 md:p-8 text-slate-800">
    <!-- 列印區塊 (PDF) -->
    <div id="print-section" style="display: none;">
        <div class="border-b-4 border-slate-900 pb-4 mb-6 flex justify-between items-end">
            <div><h1 class="text-3xl font-black mb-1">茶葉交易單據</h1><p class="text-sm text-slate-500 italic">系統正式輸出單據 (含貨架位址)</p></div>
            <div class="text-right font-bold"><h2 id="print-order-id" class="text-xl font-black font-mono">SO-XXXX</h2><p id="print-date" class="text-sm">日期: 2025-01-18</p></div>
        </div>
        <div class="grid grid-cols-2 gap-8 mb-8 text-sm">
            <div class="border-l-4 border-slate-200 pl-4">
                <p class="text-[10px] font-black text-slate-400 uppercase mb-1 tracking-widest">對象資訊</p>
                <p id="print-entity-name" class="text-lg font-black"></p>
                <p id="print-entity-phone"></p>
                <p id="print-entity-address" class="text-xs text-slate-500 break-words pr-4"></p>
            </div>
            <div class="text-right">
                <p class="text-[10px] font-black text-slate-400 uppercase mb-1 tracking-widest">性質</p>
                <p id="print-order-type" class="text-lg font-black"></p>
                <p id="print-order-status" class="font-black text-red-600 uppercase"></p>
            </div>
        </div>
        <table class="w-full text-left mb-10 border-collapse text-sm border-t-2 border-slate-900">
            <thead>
                <tr class="border-b-2 border-slate-900 bg-slate-50">
                    <th class="py-3 px-2 w-24">貨架位址</th> <!-- 強化位址欄位 -->
                    <th class="py-3 px-2">貨號/品項</th>
                    <th class="py-3 px-2 text-right">數量</th>
                    <th class="py-3 px-2 text-right">單價</th>
                    <th class="py-3 px-2 text-right">小計</th>
                </tr>
            </thead>
            <tbody id="print-items-body"></tbody>
            <tfoot>
                <tr class="border-t-2 border-slate-900 font-black">
                    <td colspan="4" class="py-4 px-2 text-right">合計總額</td>
                    <td id="print-total" class="py-4 px-2 text-right text-2xl font-mono"></td>
                </tr>
            </tfoot>
        </table>
        <div class="text-xs text-slate-400 mt-20 flex justify-between px-2 gap-10">
            <div class="border-t-2 border-slate-300 pt-2 w-1/3 text-center">經手人簽章</div>
            <div class="border-t-2 border-slate-300 pt-2 w-1/3 text-center">客戶/廠商簽章</div>
        </div>
    </div>

    <div class="max-w-7xl mx-auto no-print">
        <header class="flex flex-col lg:flex-row justify-between items-center mb-8 border-b-2 border-green-600 pb-6 gap-4">
            <h1 class="text-4xl font-black text-green-900 tracking-tighter">🍃 茶葉進銷存 <span class="text-xs font-normal text-slate-400 block lg:inline lg:ml-2 italic uppercase tracking-widest">Pro Master v2.3</span></h1>
            <div class="flex flex-wrap items-center justify-center gap-3">
                <input type="text" id="search-input" oninput="handleSearch(event)" placeholder="搜尋品名、貨號、貨架位址..." class="md:w-64 border-2 border-white rounded-2xl px-5 py-3 shadow-inner bg-white/50 outline-none focus:border-green-500 transition-all">
                <button onclick="openNewOrderModal()" class="bg-indigo-600 text-white px-6 py-3 rounded-2xl hover:bg-indigo-700 shadow-xl font-black transition-all">+ 開立單據</button>
                <button onclick="showModal('history-modal')" class="bg-white text-slate-600 px-5 py-3 rounded-2xl border-2 border-slate-200 font-bold hover:bg-slate-50 transition-all">📑 歷史單據</button>
                <button onclick="openTransformModal()" class="bg-blue-500 text-white px-5 py-3 rounded-2xl font-bold shadow-md hover:bg-blue-600">🧪 加工</button>
                <button onclick="showModal('report-modal')" class="bg-amber-500 text-white px-5 py-3 rounded-2xl font-bold shadow-md hover:bg-amber-600">📊 分析</button>
                <button onclick="showModal('settings-modal')" class="bg-slate-800 text-white px-5 py-3 rounded-2xl font-bold shadow-md">⚙️ 設定</button>
                <button onclick="showModal('entity-modal')" class="bg-white text-indigo-600 px-5 py-3 rounded-2xl border-2 border-indigo-100 font-bold">👥 對象</button>
                <button onclick="showModal('add-product-modal')" class="bg-green-600 text-white px-5 py-3 rounded-2xl font-bold">＋ 新增</button>
            </div>
        </header>

        <div class="grid grid-cols-1 md:grid-cols-3 gap-6 mb-10 text-center">
            <div class="bg-white p-6 rounded-[2.5rem] card-shadow border-l-8 border-indigo-500 hover:scale-105 transition-transform"><p class="text-[10px] font-black text-slate-400 uppercase tracking-widest mb-1">庫存總資產</p><p class="text-4xl font-black text-slate-800" id="stat-total-value">$0</p></div>
            <div class="bg-white p-6 rounded-[2rem] card-shadow border-l-8 border-green-50 hover:scale-105 transition-transform"><p class="text-[10px] font-black text-slate-400 uppercase tracking-widest mb-1">品項 SKU</p><p class="text-4xl font-black text-slate-800" id="stat-total-items">0</p></div>
            <div class="bg-white p-6 rounded-[2rem] card-shadow border-l-8 border-red-500 hover:scale-105 transition-transform"><p class="text-[10px] font-black text-slate-400 uppercase tracking-widest mb-1">低庫存提醒</p><p class="text-4xl font-black text-red-600" id="stat-low-stock">0</p></div>
        </div>
        <div id="product-list" class="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-8"></div>
    </div>

    <!-- 1. 設定 Modal -->
    <div id="settings-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 backdrop-blur-md no-print"><div class="bg-white rounded-[2.5rem] p-10 w-full max-w-lg shadow-2xl"><h2 class="text-2xl font-black mb-6 text-slate-800 border-b-4 border-slate-100 pb-3 italic">⚙️ 系統與自動化設定</h2><div class="space-y-6"><div><label class="block text-xs font-black text-indigo-600 mb-2 uppercase tracking-widest">n8n Webhook URL</label><input type="text" id="setting-webhook-url" placeholder="https://..." class="w-full border-2 p-3 rounded-xl font-mono text-xs shadow-inner focus:border-indigo-500 outline-none"></div><div class="flex justify-end mt-8"><button onclick="closeModal('settings-modal')" class="text-slate-400 font-bold px-4">取消</button><button onclick="saveSettings()" class="bg-indigo-600 text-white px-8 py-3 rounded-xl font-black shadow-lg">儲存設定</button></div></div></div></div>

    <!-- 2. 單據歷史 Modal -->
    <div id="history-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 backdrop-blur-md no-print"><div class="bg-white rounded-[3rem] p-10 w-full max-w-6xl shadow-2xl flex flex-col max-h-[90vh]"><div class="flex justify-between items-center mb-8 border-b pb-4"><h2 class="text-3xl font-black text-slate-800 tracking-tighter italic">📑 單據管理中心</h2><button onclick="closeModal('history-modal')" class="text-slate-400 text-4xl">&times;</button></div><div class="flex-1 overflow-y-auto custom-scrollbar"><table class="w-full text-left font-bold text-sm"><thead><tr class="border-b-2 border-slate-100 text-slate-400 uppercase tracking-widest bg-slate-50"><th class="py-5 px-4">日期</th><th>單號</th><th>性質</th><th>往來對象</th><th class="text-right">總額</th><th>狀態</th><th class="text-center">操作</th></tr></thead><tbody id="history-table-body" class="text-slate-600"></tbody></table></div></div></div>

    <!-- 3. 單據開立/編輯 Modal -->
    <div id="order-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 backdrop-blur-md no-print"><div class="bg-white rounded-[3rem] p-10 w-full max-w-5xl shadow-2xl flex flex-col max-h-[90vh]"><div class="flex justify-between items-center mb-8 border-b pb-4"><h2 id="order-modal-title" class="text-3xl font-black text-indigo-900 italic">📦 交易單據作業</h2><button onclick="closeModal('order-modal')" class="text-slate-400 text-4xl">&times;</button></div><div class="grid grid-cols-1 lg:grid-cols-12 gap-10 overflow-hidden text-sm"><div class="lg:col-span-4 space-y-6"><input type="hidden" id="editing-order-id"><div><label class="block text-xs font-black text-slate-400 mb-1 uppercase">單據類型</label><select id="order-type" class="w-full border-2 p-3 rounded-xl font-bold bg-slate-50" onchange="refreshOrderEntities()"><option value="OUT">🛒 銷貨 (出庫)</option><option value="IN">🌿 進貨 (入庫)</option></select></div><div><label class="block text-xs font-black text-indigo-400 mb-1 uppercase">往來對象</label><select id="order-entity" class="w-full border-2 p-3 rounded-xl font-bold bg-white"></select></div><div><label class="block text-xs font-black text-slate-400 mb-1 uppercase">產品選取</label><select id="order-product-select" class="w-full border-2 p-3 rounded-xl font-bold mb-3 bg-white"></select><button onclick="addToCart()" class="w-full bg-indigo-50 text-indigo-600 py-3 rounded-xl font-black shadow-sm transition-all hover:bg-indigo-600 hover:text-white">+ 加入清單</button></div></div><div class="lg:col-span-8 flex flex-col bg-slate-50 rounded-[2.5rem] p-6 border border-slate-100 overflow-hidden shadow-inner"><div id="cart-items" class="flex-1 overflow-y-auto space-y-3 p-2 custom-scrollbar"></div><div class="mt-4 pt-4 border-t-2 border-white border-dashed text-right"><span class="text-slate-400 font-bold mr-4 uppercase">合計總額 (TWD)</span><span class="text-4xl font-black text-indigo-600 font-mono" id="cart-total">$0</span><button onclick="submitOrder()" id="order-submit-btn" class="w-full mt-6 bg-green-600 text-white py-5 rounded-2xl font-black text-xl shadow-xl hover:bg-green-700 transition-all active:scale-95">確認並過帳單據</button></div></div></div></div></div>

    <!-- 4. 產品新增/編輯 Modal -->
    <div id="add-product-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 no-print"><div class="bg-white rounded-[2.5rem] p-10 w-full max-w-lg shadow-2xl overflow-y-auto max-h-[90vh] text-sm font-bold"><h2 id="product-modal-title" class="text-3xl font-black mb-6 text-green-900 border-b-4 border-green-50 pb-3 italic">茶品檔案資料</h2><form id="add-product-form" onsubmit="handleAddProduct(event)" class="grid grid-cols-2 gap-4"><input type="hidden" id="edit-id"><div class="col-span-2"><label class="text-xs font-black text-slate-400 uppercase tracking-widest">性質</label><select id="new-prod-type" class="w-full border-b-2 p-2 font-bold focus:border-green-600 outline-none"><option value="成品">📦 分裝成品</option><option value="原料">🌿 原料散茶</option></select></div><div class="col-span-2"><label class="text-xs font-black text-slate-400 uppercase tracking-widest">品名</label><input type="text" id="new-name" required class="w-full border-b-2 p-2 text-xl font-black outline-none focus:border-green-600"></div><div><label class="text-xs font-black text-slate-400">SKU 貨號</label><input type="text" id="new-sku" required class="w-full border-b-2 p-2 font-mono"></div><div class="col-span-2 bg-blue-50 p-5 rounded-2xl border border-blue-100"><label class="block font-black text-blue-600 mb-2 text-xs">📦 貨架位址設定 (Row A-Z + Slot 01-10)</label><div class="grid grid-cols-2 gap-4"><select id="shelf-row" class="bg-transparent border-b-2 border-blue-200 font-black"></select><select id="shelf-slot" class="bg-transparent border-b-2 border-blue-200 font-black"></select></div></div><div><label class="text-xs font-black text-slate-400">茶種</label><select id="new-category" class="w-full border-b-2 p-2 font-bold outline-none"><option>烏龍茶</option><option>普洱茶</option><option>紅茶</option><option>綠茶</option><option>白茶</option><option>其他</option></select></div><div><label class="text-xs font-black text-slate-400">產地</label><select id="new-origin" class="w-full border-b-2 p-2 font-bold outline-none"><option>阿里山</option><option>杉林溪</option><option>梨山</option><option>鹿谷</option><option>雲南</option><option>福建</option><option>其他</option></select></div><div><label class="text-xs font-black text-slate-400">年份</label><input type="number" id="new-vintage" value="2025" class="w-full border-b-2 p-2 font-mono"></div><div><label class="text-xs font-black text-slate-400">單位</label><select id="new-unit" class="w-full border-b-2 p-2 font-bold outline-none"><option value="餅">餅</option><option value="磚">磚</option><option value="包">包</option><option value="kg">kg</option><option value="g">g</option></select></div><div><label class="text-xs font-black text-indigo-500">建議售價</label><input type="number" id="new-price" value="0" class="w-full border-b-2 p-2 font-black text-indigo-600 font-mono"></div><div><label class="text-xs font-black text-red-400">安全水位</label><input type="number" id="new-safe-stock" value="10" class="w-full border-b-2 p-2 font-mono"></div><div class="col-span-2 flex justify-end mt-8 gap-3"><button type="button" onclick="closeModal('add-product-modal')" class="text-slate-400 font-bold px-4">取消</button><button type="submit" id="product-submit-btn" class="bg-green-600 text-white px-10 py-3 rounded-xl font-black shadow-lg hover:bg-green-700 transition-all">確認存檔</button></div></form></div></div>

    <!-- 5. 稽核紀錄 Modal -->
    <div id="log-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 no-print"><div class="bg-white rounded-[3rem] shadow-2xl w-full max-w-6xl max-h-[85vh] overflow-hidden flex flex-col"><div class="p-8 border-b flex justify-between items-center bg-slate-50"><h2 id="log-modal-title" class="text-2xl font-black text-slate-800 tracking-tighter italic">商品異動稽核紀錄 (大字體版)</h2><button onclick="closeModal('log-modal')" class="text-slate-400 text-4xl">&times;</button></div><div class="p-6 overflow-y-auto flex-1 custom-scrollbar"><table class="w-full text-left font-bold text-sm border-collapse"><thead><tr class="border-b-2 border-slate-100 text-slate-400 uppercase tracking-widest bg-slate-50"><th class="py-5 px-3">發生時間</th><th>類型</th><th>對象</th><th>單據</th><th class="text-right">變動量</th><th class="text-right">結存庫存</th><th class="text-right">單價</th><th>原因備註</th></tr></thead><tbody id="log-table-body" class="text-slate-700"></tbody></table></div></div></div>

    <!-- 6. 其他 Modal (Entity, Transform, Report) -->
    <div id="entity-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 no-print"><div class="bg-white rounded-[2.5rem] p-10 w-full max-w-4xl shadow-2xl flex flex-col max-h-[85vh] text-sm font-bold"><div class="flex justify-between items-center mb-6 border-b pb-4"><h2 class="text-2xl font-black text-indigo-900 tracking-tighter italic">👥 往來對象維護</h2><button onclick="closeModal('entity-modal')" class="text-slate-400 text-4xl">&times;</button></div><div class="grid grid-cols-1 lg:grid-cols-3 gap-8 overflow-hidden"><div class="bg-slate-50 p-6 rounded-3xl border shadow-inner"><h3 class="font-bold mb-4 text-slate-500">新增對象</h3><form onsubmit="handleEntityAdd(event)" class="space-y-4"><select id="ent-type" class="w-full border p-3 rounded-xl font-bold bg-white"><option value="SUPPLIER">🌿 供應商</option><option value="CUSTOMER">🛒 客戶</option></select><input type="text" id="ent-name" required placeholder="名稱" class="w-full border p-3 rounded-xl shadow-inner"><input type="text" id="ent-contact" placeholder="聯絡人" class="w-full border p-3 rounded-xl shadow-inner"><input type="text" id="ent-phone" placeholder="電話" class="w-full border p-3 rounded-xl shadow-inner"><input type="text" id="ent-address" placeholder="地址" class="w-full border p-3 rounded-xl shadow-inner"><button type="submit" class="w-full bg-indigo-600 text-white py-3 rounded-xl font-bold shadow-lg">建立對象</button></form></div><div class="lg:col-span-2 overflow-y-auto custom-scrollbar"><table class="w-full text-left font-bold border-collapse"><thead class="sticky top-0 bg-white border-b"><tr class="text-slate-400"><th class="py-3">類型</th><th>名稱</th><th>聯絡人</th><th>電話</th></tr></thead><tbody id="entity-table-body"></tbody></table></div></div></div></div>
    
    <div id="transform-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 no-print"><div class="bg-white rounded-[2.5rem] p-10 w-full max-w-lg shadow-2xl"><h2 class="text-2xl font-black mb-6 text-blue-600 italic">🧪 加工/分裝作業</h2><form onsubmit="handleTransform(event)" class="space-y-4 text-sm font-bold"><div><label class="block text-xs text-slate-400 mb-1">原料來源 (扣除庫存)</label><select id="trans-source-id" class="w-full border p-2 rounded-xl" onchange="updateTransUnit('source')"></select></div><div class="flex gap-2 items-center"><input type="number" id="trans-source-qty" step="0.01" placeholder="消耗數量" class="w-full border p-2 rounded-xl"><span id="trans-source-unit" class="text-xs text-slate-400 w-8"></span></div><hr><div><label class="block text-xs text-slate-400 mb-1">產出成品 (增加庫存)</label><select id="trans-target-id" class="w-full border p-2 rounded-xl" onchange="updateTransUnit('target')"></select></div><div class="flex gap-2 items-center"><input type="number" id="trans-target-qty" step="0.01" placeholder="產出數量" class="w-full border p-2 rounded-xl"><span id="trans-target-unit" class="text-xs text-slate-400 w-8"></span></div><button type="submit" class="w-full bg-blue-600 text-white py-3 rounded-xl mt-4 font-black shadow-lg">執行加工轉換</button><button type="button" onclick="closeModal('transform-modal')" class="w-full text-slate-400 mt-2">取消</button></form></div></div>

    <div id="report-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 no-print"><div class="bg-white rounded-[3rem] p-8 w-full max-w-4xl shadow-2xl"><div class="flex justify-between items-center mb-4"><h2 class="text-2xl font-black text-amber-600 italic">📊 庫存分析報表</h2><button onclick="closeModal('report-modal')" class="text-slate-400 text-3xl">&times;</button></div><div class="grid grid-cols-1 md:grid-cols-2 gap-8"><div class="h-64"><canvas id="distributionChart"></canvas></div><div class="bg-slate-50 p-4 rounded-2xl overflow-y-auto max-h-64 custom-scrollbar"><h3 class="font-bold text-slate-500 mb-2 text-xs uppercase">高毛利商品推薦 (預估)</h3><div id="profit-list" class="space-y-2"></div></div></div><div class="mt-8 text-center"><a href="/api/export/inventory" target="_blank" class="inline-block bg-slate-800 text-white px-8 py-3 rounded-xl font-bold shadow-lg hover:bg-black transition-all">📥 下載完整庫存 CSV</a></div></div></div>

    <script>
        let allProducts = []; let allEntities = []; let orderCart = []; let distChart = null;

        async function init() { 
            setupShelfSelectors(); await fetchEntities(); await fetchProducts(); await fetchSettings();
        }

        function setupShelfSelectors() {
            const rowSel = document.getElementById('shelf-row'); const slotSel = document.getElementById('shelf-slot');
            if (!rowSel) return;
            rowSel.innerHTML = ""; slotSel.innerHTML = "";
            for (let i = 0; i < 26; i++) { const char = String.fromCharCode(65 + i); rowSel.innerHTML += `<option value="${char}">第 ${char} 排</option>`; }
            for (let i = 1; i <= 10; i++) { const num = i.toString().padStart(2, '0'); slotSel.innerHTML += `<option value="${num}">第 ${num} 格</option>`; }
        }

        async function fetchSettings() { const res = await fetch('/api/settings'); const data = await res.json(); document.getElementById('setting-webhook-url').value = data.n8n_webhook_url; }
        async function saveSettings() { const url = document.getElementById('setting-webhook-url').value; await fetch('/api/settings', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({n8n_webhook_url: url}) }); alert("設定已儲存"); closeModal('settings-modal'); }

        async function fetchProducts() { const res = await fetch('/api/products'); allProducts = await res.json(); renderProducts(allProducts); renderProductSelects(); fetchStats(); }
        async function fetchEntities() {
            const res = await fetch('/api/entities'); allEntities = await res.json();
            document.getElementById('entity-table-body').innerHTML = allEntities.map(e => `<tr class="border-b border-slate-50 hover:bg-slate-50 transition"><td class="py-4 px-1"><span class="${e.type==='SUPPLIER'?'bg-orange-100 text-orange-600':'bg-blue-100 text-blue-600'} px-3 py-1 rounded-lg text-[10px] font-black">${e.type==='SUPPLIER'?'供應商':'客戶'}</span></td><td class="font-bold text-slate-700">${e.name}</td><td class="text-slate-500 font-bold">${e.contact_person || '-'}</td><td class="font-mono text-slate-400 font-bold">${e.phone || '-'}</td></tr>`).join('');
            refreshOrderEntities();
        }

        async function fetchStats() { const res = await fetch('/api/stats'); const data = await res.json(); document.getElementById('stat-total-value').innerText = `$${data.total_value.toLocaleString()}`; document.getElementById('stat-total-items').innerText = data.total_items; document.getElementById('stat-low-stock').innerText = data.low_stock_count; updateCharts(data); }
        function updateCharts(data) {
            const ctx = document.getElementById('distributionChart')?.getContext('2d'); if (!ctx) return;
            if (distChart) distChart.destroy();
            distChart = new Chart(ctx, { type: 'doughnut', data: { labels: data.distribution.map(d => d.name), datasets: [{ data: data.distribution.map(d => d.value), backgroundColor: ['#10b981','#6366f1','#f59e0b','#ef4444','#8b5cf6','#ec4899'] }] }, options: { plugins: { legend: { position: 'bottom', labels: { font: { weight: 'bold' } } } } } });
            const sorted = [...allProducts].filter(p => p.prod_type === '成品').map(p => ({...p, margin: p.price - p.avg_cost})).sort((a,b) => b.margin - a.margin).slice(0, 5);
            document.getElementById('profit-list').innerHTML = sorted.map(p => `<div class="bg-white p-4 rounded-2xl shadow-sm border border-slate-100 flex justify-between items-center"><div><p class="text-[10px] font-black text-slate-300">#${p.sku}</p><p class="font-black text-sm text-slate-700">${p.name}</p></div><p class="text-lg font-black text-green-700 font-mono font-bold">$${p.margin.toFixed(1)}</p></div>`).join('') || '<p class="text-center opacity-30 italic">分析中</p>';
        }

        function renderProducts(prods) {
            const container = document.getElementById('product-list');
            if (prods.length === 0) { container.innerHTML = '<div class="col-span-full py-20 text-center text-slate-300 font-black italic opacity-50"><p class="text-7xl mb-4">🍵</p><p class="text-2xl font-black">倉庫目前尚無茶品資料</p></div>'; return; }
            container.innerHTML = prods.map(p => {
                const low = p.current_stock <= p.safe_stock;
                const tColor = p.prod_type === '原料' ? 'bg-orange-50 text-orange-600 border-orange-100' : 'bg-blue-50 text-blue-600 border-blue-100';
                return `<div class="bg-white rounded-[2.5rem] shadow-xl hover:shadow-2xl transition-all duration-500 p-8 border-t-[12px] ${low ? 'border-red-500' : 'border-green-600'} flex flex-col justify-between overflow-hidden group relative">
                    ${low ? '<div class="absolute -right-12 top-6 bg-red-500 text-white text-[10px] font-black py-1 px-12 rotate-45 shadow-lg animate-pulse tracking-widest">補貨</div>' : ''}
                    <div>
                        <div class="flex justify-between mb-4">
                            <div class="flex-1">
                                <div class="flex items-center gap-2 mb-3">
                                    <span class="bg-slate-100 text-slate-400 px-3 py-1 rounded-xl text-[10px] font-mono font-black border">#${p.sku}</span>
                                    <span class="${tColor} px-3 py-1 rounded-xl text-[10px] font-black border uppercase italic tracking-widest">${p.prod_type}</span>
                                    <span onclick="openEditModal(${p.id})" class="bg-indigo-600 text-white px-3 py-1 rounded-xl text-[10px] font-black border uppercase shadow-sm tracking-widest font-mono cursor-pointer hover:bg-indigo-700 transition" title="點擊修改貨架位址">${p.location || 'N/A'}</span>
                                </div>
                                <h3 class="text-2xl font-black text-slate-900 mt-2 group-hover:text-green-800 transition tracking-tighter uppercase italic">${p.name}</h3>
                                <p class="text-xs text-slate-400 font-bold mt-1 uppercase italic font-black opacity-60">${p.category} · ${p.vintage}年 · ${p.origin}</p>
                            </div>
                        </div>
                        <div class="grid grid-cols-2 gap-4 bg-slate-50 p-6 rounded-[2rem] border mb-4 shadow-inner">
                            <div><p class="text-[9px] font-black text-slate-400 uppercase tracking-widest">現有庫存量</p><p class="text-3xl font-black font-mono ${low?'text-red-600':'text-slate-800'}">${p.current_stock.toLocaleString()}<span class="text-xs font-normal opacity-40 ml-1 font-sans italic">${p.base_unit}</span></p></div>
                            <div class="text-right border-l pl-5 border-slate-200"><p class="text-[9px] font-black text-slate-400 uppercase tracking-widest">平均成本</p><p class="text-xl font-mono font-black text-indigo-700 tracking-tighter font-bold">$${p.avg_cost.toFixed(1)}</p></div>
                        </div>
                        <!-- 快速進出貨按鈕區 -->
                        <div class="flex gap-2 mb-4">
                            <button onclick="quickOrder(${p.id}, 'IN')" class="flex-1 bg-green-50 text-green-600 py-2.5 rounded-xl font-black text-xs hover:bg-green-600 hover:text-white transition-all shadow-sm border border-green-100">快速進貨</button>
                            <button onclick="quickOrder(${p.id}, 'OUT')" class="flex-1 bg-red-50 text-red-600 py-2.5 rounded-xl font-black text-xs hover:bg-red-600 hover:text-white transition-all shadow-sm border border-red-100">快速銷貨</button>
                        </div>
                    </div>
                    <div class="flex flex-col gap-2 pt-2 border-t border-dashed border-slate-100">
                        <!-- 修改艙位按鈕 -->
                        <button onclick="openEditModal(${p.id})" class="w-full text-sm font-black text-indigo-500 hover:text-indigo-700 text-left transition-all active:scale-95 uppercase tracking-widest italic">✏️ 編輯茶品 / 修改艙位</button>
                        <button onclick="viewLogs(${p.id}, '${p.name}')" class="w-full text-sm font-black text-slate-400 hover:text-green-600 text-left transition-all active:scale-95 uppercase tracking-widest italic">🔍 檢視詳細稽核明細</button>
                    </div>
                </div>`;
            }).join('');
        }

        function quickOrder(pid, type) {
            document.getElementById('editing-order-id').value = ''; orderCart = []; 
            const prod = allProducts.find(x => x.id == pid);
            orderCart.push({ product_id: prod.id, name: prod.name, sku: prod.sku, unit: prod.base_unit, qty: 1, unit_price: prod.price || 0 });
            document.getElementById('order-type').value = type; refreshOrderEntities(); renderCart(); showModal('order-modal');
        }

        async function refreshOrderHistory() {
            const res = await fetch('/api/orders'); const data = await res.json();
            document.getElementById('history-table-body').innerHTML = data.map(o => `
                <tr class="border-b border-slate-50 hover:bg-slate-50 transition">
                    <td class="py-6 px-4 font-mono text-[10px] text-slate-400 font-bold tracking-tighter">${new Date(o.created_at).toLocaleString()}</td>
                    <td class="font-mono text-indigo-600 font-black tracking-tighter text-sm">${o.id}</td>
                    <td><span class="px-3 py-1 rounded-lg text-[10px] font-black tracking-widest ${o.type==='IN'?'bg-orange-100 text-orange-600':'bg-blue-100 text-blue-600'} border uppercase">${o.type==='IN'?'進貨':'銷售'}</span></td>
                    <td class="font-black text-slate-700 text-sm italic">${o.entity_name || '未指定'}</td>
                    <td class="text-right font-black font-mono text-indigo-700 px-4 text-lg">$${o.total_amount.toLocaleString()}</td>
                    <td><span class="px-2 py-1 rounded text-[10px] font-black tracking-widest ${o.status==='ACTIVE'?'text-green-500':'text-red-400 line-through opacity-50'}">${o.status==='ACTIVE'?'有效':'作廢'}</span></td>
                    <td class="text-center flex justify-center gap-2 py-4">
                        <button onclick="printOrder('${o.id}')" class="bg-white border-2 border-slate-100 hover:border-slate-300 p-2 rounded-xl shadow-sm transition-all" title="PDF 列印">🖨️</button>
                        ${o.status==='ACTIVE' ? `<button onclick="editOrder('${o.id}')" class="bg-indigo-50 text-indigo-600 p-2 rounded-xl border border-indigo-100 hover:bg-indigo-600 hover:text-white transition-all">✏️</button>` : ''}
                        ${o.status==='ACTIVE' ? `<button onclick="voidOrder('${o.id}')" class="text-red-400 hover:bg-red-600 hover:text-white transition-all font-black text-xs border border-red-100 px-4 py-2 rounded-xl">作廢</button>` : ''}
                    </td>
                </tr>`).join('');
        }

        async function printOrder(orderId) {
            const res = await fetch(`/api/orders/${orderId}`); const data = await res.json();
            const o = data.order; const items = data.items;
            document.getElementById('print-order-id').innerText = o.id;
            document.getElementById('print-date').innerText = '列印日期: ' + new Date().toLocaleDateString();
            document.getElementById('print-entity-name').innerText = o.entity_name || '散客/未指定';
            document.getElementById('print-entity-phone').innerText = '電話: ' + (o.entity_phone || '-');
            document.getElementById('print-entity-address').innerText = '地址: ' + (o.entity_address || '-');
            document.getElementById('print-order-type').innerText = o.type === 'IN' ? '採購進貨單 (PO)' : '銷貨出庫單 (SO)';
            document.getElementById('print-order-status').innerText = o.status === 'VOIDED' ? '[ 此單據已作廢 - VOIDED ]' : '';
            // 貨架位址顯示於第一欄，字體加粗
            document.getElementById('print-items-body').innerHTML = items.map(i => `<tr class="border-b border-slate-100"><td class="py-4 px-2 font-mono text-indigo-600 font-black text-lg border-r border-slate-100">${i.shelf_location || '--'}</td><td class="py-4 px-2 font-black">${i.product_name}<br><span class="text-[10px] text-slate-400 font-normal">#${i.product_sku} · ${i.vintage}年 · ${i.origin}</span></td><td class="py-4 px-2 text-right font-black font-mono">${i.qty}</td><td class="py-4 px-2 text-right font-bold italic opacity-50 font-mono text-xs">${i.base_unit}</td><td class="py-4 px-2 text-right font-mono tracking-tighter text-sm">$${i.unit_price.toFixed(1)}</td><td class="py-4 px-2 text-right font-mono font-black text-lg">$${(i.qty * i.unit_price).toFixed(1)}</td></tr>`).join('');
            document.getElementById('print-total').innerText = '$' + o.total_amount.toLocaleString();
            const ps = document.getElementById('print-section'); ps.style.display = 'block'; window.print(); ps.style.display = 'none';
        }

        function showModal(id) { document.getElementById(id).classList.remove('hidden'); if(id==='history-modal') refreshOrderHistory(); if(id==='report-modal') fetchStats(); }
        function closeModal(id) { 
            document.getElementById(id).classList.add('hidden'); 
            if(id==='order-modal') { orderCart = []; document.getElementById('editing-order-id').value = ''; document.getElementById('order-modal-title').innerText = "📦 開立單據"; document.getElementById('order-type').disabled = false; }
            if(id==='add-product-modal') { document.getElementById('add-product-form').reset(); document.getElementById('edit-id').value = ''; document.getElementById('product-modal-title').innerText = "茶品資料管理"; setupShelfSelectors(); }
        }

        async function openNewOrderModal() { document.getElementById('editing-order-id').value = ''; orderCart = []; renderCart(); showModal('order-modal'); }
        async function editOrder(orderId) {
            const res = await fetch(`/api/orders/${orderId}`); const data = await res.json();
            const o = data.order; const items = data.items;
            document.getElementById('editing-order-id').value = orderId;
            document.getElementById('order-modal-title').innerText = `✏️ 修改單據 ${orderId}`;
            document.getElementById('order-type').value = o.type; document.getElementById('order-type').disabled = true;
            refreshOrderEntities(); document.getElementById('order-entity').value = o.entity_id;
            orderCart = items.map(i => ({ product_id: i.product_id, name: i.product_name, sku: i.product_sku, unit: i.base_unit, qty: i.qty, unit_price: i.unit_price }));
            renderCart(); closeModal('history-modal'); showModal('order-modal');
        }

        async function handleAddProduct(e) {
            e.preventDefault(); const id = document.getElementById('edit-id').value;
            const loc = document.getElementById('shelf-row').value + document.getElementById('shelf-slot').value;
            const data = { sku: document.getElementById('new-sku').value, name: document.getElementById('new-name').value, category: document.getElementById('new-category').value, origin: document.getElementById('new-origin').value, vintage: parseInt(document.getElementById('new-vintage').value || 2025), base_unit: document.getElementById('new-unit').value, price: parseFloat(document.getElementById('new-price').value || 0), location: loc, safe_stock: parseFloat(document.getElementById('new-safe-stock').value || 10), prod_type: document.getElementById('new-prod-type').value };
            const res = await fetch(id ? `/api/products/${id}` : '/api/products', { method: id ? 'PUT' : 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data) });
            if (res.ok) { fetchProducts(); closeModal('add-product-modal'); } else { alert("SKU 重複"); }
        }

        function openEditModal(id) {
            const p = allProducts.find(x => x.id == id);
            document.getElementById('edit-id').value = p.id; document.getElementById('new-name').value = p.name;
            document.getElementById('new-sku').value = p.sku; document.getElementById('new-unit').value = p.base_unit;
            document.getElementById('new-price').value = p.price; document.getElementById('new-safe-stock').value = p.safe_stock;
            document.getElementById('new-prod-type').value = p.prod_type; document.getElementById('new-category').value = p.category;
            document.getElementById('new-origin').value = p.origin; document.getElementById('new-vintage').value = p.vintage;
            if(p.location && p.location.length >= 3) { document.getElementById('shelf-row').value = p.location.substring(0, 1); document.getElementById('shelf-slot').value = p.location.substring(1); }
            document.getElementById('product-modal-title').innerText = "✏️ 編輯茶品資料 (修改艙位)"; showModal('add-product-modal');
        }

        async function deleteProduct(id, name) { if(!confirm(`確定要刪除 [${name}] 嗎？`)) return; const res = await fetch(`/api/products/${id}`, { method: 'DELETE' }); if (!res.ok) alert("已有歷史紀錄不可刪除。"); else fetchProducts(); }
        function refreshOrderEntities() {
            const type = document.getElementById('order-type').value;
            const targetType = type === 'IN' ? 'SUPPLIER' : 'CUSTOMER';
            const select = document.getElementById('order-entity');
            if (select) select.innerHTML = allEntities.filter(e => e.type === targetType).map(e => `<option value="${e.id}">${e.name}</option>`).join('') || '<option value="">請先建立對象</option>';
        }

        function renderProductSelects() {
            const select = document.getElementById('order-product-select'); if (!select) return;
            select.innerHTML = '<option value="">選取茶品...</option>' + allProducts.map(p => `<option value="${p.id}">${p.sku} - ${p.name} (存: ${p.current_stock})</option>`).join('');
            document.getElementById('trans-source-id').innerHTML = '<option value="">原料來源...</option>' + allProducts.filter(p => p.prod_type==='原料').map(p => `<option value="${p.id}" data-unit="${p.base_unit}">${p.sku} - ${p.name}</option>`).join('');
            document.getElementById('trans-target-id').innerHTML = '<option value="">成品目標...</option>' + allProducts.filter(p => p.prod_type==='成品').map(p => `<option value="${p.id}" data-unit="${p.base_unit}">${p.sku} - ${p.name}</option>`).join('');
        }

        function addToCart() {
            const pid = document.getElementById('order-product-select').value; if (!pid || orderCart.find(x => x.product_id == pid)) return;
            const p = allProducts.find(x => x.id == pid);
            orderCart.push({ product_id: p.id, name: p.name, sku: p.sku, unit: p.base_unit, qty: 1, unit_price: p.price || 0 }); renderCart();
        }

        function renderCart() {
            let total = 0;
            document.getElementById('cart-items').innerHTML = orderCart.map(i => {
                total += i.qty * i.unit_price;
                return `<div class="bg-white p-5 rounded-[1.5rem] flex items-center gap-4 border border-slate-200 shadow-sm"><div class="flex-1 font-bold text-sm"><p class="text-[10px] text-slate-300 font-black tracking-widest">#${i.sku}</p><p class="text-slate-700">${i.name}</p></div><input type="number" step="0.01" value="${i.qty}" onchange="updateCart(${i.product_id},'qty',this.value)" class="w-20 border rounded p-2 text-center font-bold font-mono outline-none focus:border-indigo-400"><span class="text-xs text-slate-400 font-bold w-6 uppercase italic">${i.unit}</span><input type="number" step="0.01" value="${i.unit_price}" onchange="updateCart(${i.product_id},'unit_price',this.value)" class="w-28 border rounded p-2 text-indigo-600 text-right font-black font-mono outline-none focus:border-indigo-400"><button onclick="orderCart=orderCart.filter(x=>x.product_id!=${i.product_id});renderCart();" class="text-red-400 font-bold px-3 transition-all hover:text-red-600">✕</button></div>`;
            }).join('') || '<div class="text-center py-20 opacity-20 italic font-black text-2xl">清單目前空白</div>';
            document.getElementById('cart-total').innerText = `$${total.toLocaleString()}`;
        }

        function updateCart(id, f, v) { const i = orderCart.find(x => x.product_id == id); if(i) i[f] = parseFloat(v); renderCart(); }

        async function submitOrder() {
            if(orderCart.length===0) return;
            const editingId = document.getElementById('editing-order-id').value;
            const data = { type: document.getElementById('order-type').value, entity_id: parseInt(document.getElementById('order-entity').value), items: orderCart.map(x => ({product_id: x.product_id, qty: x.qty, unit_price: x.unit_price})), note: editingId ? "修改過帳" : "單據過帳" };
            const res = await fetch(editingId ? `/api/orders/${editingId}` : '/api/orders', { method: editingId ? 'PUT' : 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data) });
            if (res.ok) { alert("過帳成功！庫存已即時更新。"); orderCart = []; closeModal('order-modal'); fetchProducts(); } else { const err = await res.json(); alert("操作失敗: " + err.detail); }
        }

        async function voidOrder(id) { if(!confirm(`確定要作廢？`)) return; const res = await fetch(`/api/orders/${id}/void`, { method: 'POST' }); if (res.ok) { alert("沖銷成功"); refreshOrderHistory(); fetchProducts(); } }

        function openTransformModal() { renderProductSelects(); showModal('transform-modal'); }
        function updateTransUnit(t) { const s = document.getElementById(`trans-${t}-id`); document.getElementById(`trans-${t}-unit`).innerText = s.options[s.selectedIndex]?.dataset.unit || ''; }
        async function handleTransform(e) {
            e.preventDefault(); const data = { source_id: parseInt(document.getElementById('trans-source-id').value), target_id: parseInt(document.getElementById('trans-target-id').value), source_qty: parseFloat(document.getElementById('trans-source-qty').value), target_qty: parseFloat(document.getElementById('trans-target-qty').value), reason: "分裝作業" };
            const res = await fetch('/api/inventory/transform', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data) });
            if (res.ok) { alert("加工成功"); closeModal('transform-modal'); fetchProducts(); }
        }

        async function handleEntityAdd(e) {
            e.preventDefault(); const data = { type: document.getElementById('ent-type').value, name: document.getElementById('ent-name').value, contact_person: document.getElementById('ent-contact').value, phone: document.getElementById('ent-phone').value, address: document.getElementById('ent-address').value };
            const res = await fetch('/api/entities', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data) });
            if(res.ok) { fetchEntities(); e.target.reset(); }
        }

        async function viewLogs(id, name) {
            const res = await fetch(`/api/logs/${id}`); const logs = await res.json();
            document.getElementById('log-modal-title').innerText = `${name} - 異動稽核日誌`;
            document.getElementById('log-table-body').innerHTML = logs.map(l => `
                <tr class="border-b border-slate-100 hover:bg-slate-50 transition">
                    <td class="py-5 px-3 font-mono text-sm text-slate-400 font-bold">${new Date(l.timestamp).toLocaleString()}</td>
                    <td class="px-3"><span class="px-3 py-1.5 rounded text-[10px] font-black tracking-widest ${l.type==='VOID'?'bg-red-50 text-red-500 border-red-200':'bg-indigo-50 text-indigo-600 border-indigo-200'} border uppercase">${l.type}</span></td>
                    <td class="px-3 text-sm font-black text-slate-700">${l.entity_name || '-'}</td>
                    <td class="px-3 font-mono text-xs text-slate-400 font-bold uppercase tracking-tighter">${l.order_id || '--'}</td>
                    <td class="px-3 text-right font-black text-sm ${l.delta_qty > 0 ? 'text-green-600' : 'text-red-600'} font-mono">${l.delta_qty > 0 ? '+' : ''}${l.delta_qty}</td>
                    <td class="px-3 text-right text-slate-500 text-sm font-black font-mono opacity-60">${l.after_qty}</td>
                    <td class="px-3 text-right font-mono text-sm font-black text-indigo-700">$${l.unit_price.toFixed(1)}</td>
                    <td class="px-3 text-slate-400 italic text-sm font-bold tracking-tighter">${l.reason || '-'}</td>
                </tr>`).join('');
            showModal('log-modal');
        }

        function filterByType(type) {
            const btns = { 'all': 'filter-all', '原料': 'filter-raw', '成品': 'filter-prod' };
            Object.keys(btns).forEach(k => { document.getElementById(btns[k]).className = (k === type) ? "px-4 py-2 rounded-xl text-sm font-bold bg-green-600 text-white shadow-sm border border-green-700 transition-all" : "px-4 py-2 rounded-xl text-sm font-bold text-slate-500 hover:bg-slate-50"; });
            renderProducts(type === 'all' ? allProducts : allProducts.filter(p => p.prod_type === type));
        }

        function handleSearch(e) { 
            const q = e.target.value.toLowerCase(); 
            const filtered = allProducts.filter(p => p.name.toLowerCase().includes(q) || p.sku.toLowerCase().includes(q) || (p.location && p.location.toLowerCase().includes(q)));
            renderProducts(filtered); 
        }

        window.onload = init;
    </script>
</body>
</html>
"""

if __name__ == "__main__":
    import uvicorn
    # 執行指令: python app.py
    uvicorn.run(app, host="0.0.0.0", port=8000)