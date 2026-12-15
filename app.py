import sqlite3
import json
import csv
import io
from datetime import datetime
from typing import List, Optional
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel

# --- 1. 系統配置與初始化 ---
app = FastAPI(title="茶葉進銷存系統 (Master Pro)")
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
            location TEXT, -- 貨架位址，如 A01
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

    # 庫存異動日誌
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

# --- 3. 後端 API 核心 ---

@app.get("/api/stats")
def get_stats():
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute("SELECT SUM(current_stock * avg_cost) FROM products")
    total_val = cursor.fetchone()[0] or 0
    cursor.execute("SELECT COUNT(*) FROM products")
    total_items = cursor.fetchone()[0] or 0
    cursor.execute("SELECT COUNT(*) FROM products WHERE current_stock <= safe_stock")
    low_stock = cursor.fetchone()[0] or 0
    cursor.execute("SELECT category, SUM(current_stock * avg_cost) FROM products GROUP BY category")
    dist = [{"name": r[0], "value": r[1]} for r in cursor.fetchall()]
    conn.close()
    return {"total_value": round(total_val, 1), "total_items": total_items, "low_stock_count": low_stock, "distribution": dist}

@app.get("/api/products")
def get_products():
    conn = sqlite3.connect(DB_FILE); conn.row_factory = sqlite3.Row
    # 預設按貨架位址排序，方便巡倉
    prods = [dict(r) for r in conn.execute("SELECT * FROM products ORDER BY location ASC, id DESC").fetchall()]
    conn.close(); return prods

@app.post("/api/products")
def add_product(prod: ProductCreate):
    conn = sqlite3.connect(DB_FILE)
    try:
        conn.execute("""INSERT INTO products (sku, name, category, origin, vintage, base_unit, price, location, safe_stock, prod_type)
                        VALUES (?,?,?,?,?,?,?,?,?,?)""", 
                     (prod.sku, prod.name, prod.category, prod.origin, prod.vintage, prod.base_unit, prod.price, prod.location, prod.safe_stock, prod.prod_type))
        conn.commit(); return {"status": "success"}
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
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM inventory_logs WHERE product_id = ?", (product_id,))
    if cursor.fetchone()[0] > 0: raise HTTPException(status_code=400, detail="已有交易紀錄，不可刪除品項。")
    cursor.execute("DELETE FROM products WHERE id = ?", (product_id,))
    conn.commit(); conn.close(); return {"status": "success"}

@app.get("/api/orders")
def list_orders():
    conn = sqlite3.connect(DB_FILE); conn.row_factory = sqlite3.Row
    query = """
        SELECT o.*, e.name as entity_name 
        FROM orders o 
        LEFT JOIN entities e ON o.entity_id = e.id 
        ORDER BY o.created_at DESC
    """
    orders = [dict(r) for r in conn.execute(query).fetchall()]
    conn.close(); return orders

@app.get("/api/orders/{order_id}")
def get_order_details(order_id: str):
    conn = sqlite3.connect(DB_FILE); conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("""
        SELECT o.*, e.name as entity_name, e.phone as entity_phone, e.address as entity_address 
        FROM orders o 
        LEFT JOIN entities e ON o.entity_id = e.id 
        WHERE o.id = ?
    """, (order_id,))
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
    conn.close()
    return {"order": dict(order), "items": items}

@app.post("/api/orders")
def create_order(order: OrderCreate):
    conn = sqlite3.connect(DB_FILE); cursor = conn.cursor()
    try:
        prefix = "SO" if order.type == "OUT" else "PO"
        # 加上微秒，避免同一秒內建立同類型單據時單號撞號
        order_no = f"{prefix}{datetime.now().strftime('%Y%m%d%H%M%S%f')}"
        total_amt = sum(item.qty * item.unit_price for item in order.items)
        cursor.execute("INSERT INTO orders (id, type, entity_id, total_amount, note) VALUES (?,?,?,?,?)",
                       (order_no, order.type, order.entity_id, total_amt, order.note))
        for item in order.items:
            cursor.execute("SELECT current_stock, avg_cost FROM products WHERE id = ?", (item.product_id,))
            old_qty, old_avg_cost = cursor.fetchone()
            if order.type == 'OUT':
                if old_qty < item.qty: raise Exception(f"庫存不足")
                new_qty = old_qty - item.qty
                new_avg_cost = old_avg_cost
            else:
                new_qty = old_qty + item.qty
                new_avg_cost = ((old_qty * old_avg_cost) + (item.qty * item.unit_price)) / new_qty if new_qty > 0 else old_avg_cost
            cursor.execute("UPDATE products SET current_stock = ?, avg_cost = ? WHERE id = ?", (new_qty, new_avg_cost, item.product_id))
            cursor.execute("INSERT INTO inventory_logs (product_id, entity_id, order_id, type, delta_qty, before_qty, after_qty, unit_price, reason) VALUES (?,?,?,?,?,?,?,?,?)",
                           (item.product_id, order.entity_id, order_no, order.type, item.qty if order.type == 'IN' else -item.qty, old_qty, new_qty, item.unit_price, order.note))
        conn.commit(); return {"status": "success", "order_no": order_no}
    except Exception as e: conn.rollback(); raise HTTPException(status_code=400, detail=str(e))
    finally: conn.close()

@app.put("/api/orders/{order_id}")
def update_existing_order(order_id: str, order_data: OrderCreate):
    conn = sqlite3.connect(DB_FILE); cursor = conn.cursor()
    try:
        cursor.execute("SELECT status, type FROM orders WHERE id = ?", (order_id,))
        row = cursor.fetchone()
        if not row or row[0] == 'VOIDED': raise Exception("單據無法編輯")
        cursor.execute("SELECT product_id, delta_qty, unit_price, type FROM inventory_logs WHERE order_id = ? AND type IN ('IN', 'OUT')", (order_id,))
        old_logs = cursor.fetchall()
        for pid, delta, price, log_type in old_logs:
            cursor.execute("SELECT current_stock, avg_cost FROM products WHERE id = ?", (pid,))
            curr_qty, curr_avg_cost = cursor.fetchone()
            reversed_qty = curr_qty - delta
            # 沖銷舊進貨單時比照作廢，把該批成本自總成本扣除還原平均成本
            if log_type == 'IN' and delta > 0:
                if reversed_qty > 0:
                    reversed_avg_cost = ((curr_qty * curr_avg_cost) - (delta * price)) / reversed_qty
                elif reversed_qty == 0:
                    reversed_avg_cost = 0
                else:
                    reversed_avg_cost = curr_avg_cost
            else:
                reversed_avg_cost = curr_avg_cost
            cursor.execute("UPDATE products SET current_stock = ?, avg_cost = ? WHERE id = ?", (reversed_qty, reversed_avg_cost, pid))
        cursor.execute("DELETE FROM inventory_logs WHERE order_id = ? AND type IN ('IN', 'OUT')", (order_id,))
        new_total = sum(i.qty * i.unit_price for i in order_data.items)
        cursor.execute("UPDATE orders SET entity_id = ?, total_amount = ?, note = ? WHERE id = ?", 
                       (order_data.entity_id, new_total, order_data.note, order_id))
        for item in order_data.items:
            cursor.execute("SELECT current_stock, avg_cost FROM products WHERE id = ?", (item.product_id,))
            res = cursor.fetchone()
            old_qty, old_avg_cost = res
            if order_data.type == 'OUT':
                if old_qty < item.qty: raise Exception(f"庫存不足")
                new_qty = old_qty - item.qty
                new_avg_cost = old_avg_cost
            else:
                new_qty = old_qty + item.qty
                new_avg_cost = ((old_qty * old_avg_cost) + (item.qty * item.unit_price)) / new_qty if new_qty > 0 else old_avg_cost
            cursor.execute("UPDATE products SET current_stock = ?, avg_cost = ? WHERE id = ?", (new_qty, new_avg_cost, item.product_id))
            cursor.execute("INSERT INTO inventory_logs (product_id, entity_id, order_id, type, delta_qty, before_qty, after_qty, unit_price, reason) VALUES (?,?,?,?,?,?,?,?,?)",
                           (item.product_id, order_data.entity_id, order_id, order_data.type, item.qty if order_data.type == 'IN' else -item.qty, old_qty, new_qty, item.unit_price, order_data.note))
        conn.commit(); return {"status": "success"}
    except Exception as e: conn.rollback(); raise HTTPException(status_code=400, detail=str(e))
    finally: conn.close()

@app.post("/api/orders/{order_id}/void")
def void_order(order_id: str):
    conn = sqlite3.connect(DB_FILE); cursor = conn.cursor()
    try:
        cursor.execute("SELECT status, type FROM orders WHERE id = ?", (order_id,))
        res = cursor.fetchone()
        if not res or res[0] == 'VOIDED': raise Exception("單據不存在或已作廢")
        order_type = res[1]
        cursor.execute("SELECT product_id, delta_qty, unit_price, entity_id FROM inventory_logs WHERE order_id = ?", (order_id,))
        items = cursor.fetchall()
        for pid, delta, price, eid in items:
            cursor.execute("SELECT current_stock, avg_cost FROM products WHERE id = ?", (pid,))
            old_qty, old_avg_cost = cursor.fetchone()
            new_qty = old_qty - delta
            # 作廢進貨單時把該批成本從總成本中扣除，還原平均成本
            if order_type == 'IN' and delta > 0:
                if new_qty > 0:
                    new_avg_cost = ((old_qty * old_avg_cost) - (delta * price)) / new_qty
                elif new_qty == 0:
                    new_avg_cost = 0
                else:
                    new_avg_cost = old_avg_cost
            else:
                new_avg_cost = old_avg_cost
            cursor.execute("UPDATE products SET current_stock = ?, avg_cost = ? WHERE id = ?", (new_qty, new_avg_cost, pid))
            cursor.execute("INSERT INTO inventory_logs (product_id, entity_id, order_id, type, delta_qty, before_qty, after_qty, unit_price, reason) VALUES (?,?,?,?,?,?,?,?,?)",
                           (pid, eid, order_id, 'VOID', -delta, old_qty, new_qty, price, f"單據 {order_id} 作廢沖銷"))
        cursor.execute("UPDATE orders SET status = 'VOIDED' WHERE id = ?", (order_id,))
        conn.commit(); return {"status": "success"}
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
    conn.execute("INSERT INTO entities (name, type, contact_person, phone, address) VALUES (?,?,?,?,?)",
                 (ent.name, ent.type, ent.contact_person, ent.phone, ent.address))
    conn.commit(); conn.close(); return {"status": "success"}

@app.post("/api/inventory/transform")
def transform_inventory(req: TransformRequest):
    conn = sqlite3.connect(DB_FILE); cursor = conn.cursor()
    try:
        cursor.execute("SELECT current_stock, avg_cost, name FROM products WHERE id = ?", (req.source_id,))
        src_qty, src_cost, src_name = cursor.fetchone()
        if src_qty < req.source_qty: raise Exception("原料不足")
        cursor.execute("SELECT current_stock, avg_cost, name FROM products WHERE id = ?", (req.target_id,))
        tgt_qty, tgt_cost, tgt_name = cursor.fetchone()
        total_val = req.source_qty * src_cost
        new_tgt_qty = tgt_qty + req.target_qty
        new_tgt_cost = ((tgt_qty * tgt_cost) + total_val) / new_tgt_qty if new_tgt_qty > 0 else tgt_cost
        cursor.execute("UPDATE products SET current_stock = ? WHERE id = ?", (src_qty - req.source_qty, req.source_id))
        cursor.execute("UPDATE products SET current_stock = ?, avg_cost = ? WHERE id = ?", (new_tgt_qty, new_tgt_cost, req.target_id))
        cursor.execute("INSERT INTO inventory_logs (product_id, type, delta_qty, before_qty, after_qty, unit_price, reason) VALUES (?, '加工消耗', ?, ?, ?, ?, ?)",
                       (req.source_id, -req.source_qty, src_qty, src_qty-req.source_qty, src_cost, f"分裝至 {tgt_name}"))
        cursor.execute("INSERT INTO inventory_logs (product_id, type, delta_qty, before_qty, after_qty, unit_price, reason) VALUES (?, '加工產出', ?, ?, ?, ?, ?)",
                       (req.target_id, req.target_qty, tgt_qty, new_tgt_qty, total_val/req.target_qty, f"由 {src_name} 分裝"))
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
    writer.writerow(['貨號', '品名', '性質', '茶種', '產地', '貨架位址', '庫存', '單位', '平均成本', '建議售價', '資產總值'])
    writer.writerows(rows)
    return StreamingResponse(iter([output.getvalue()]), media_type="text/csv", headers={"Content-Disposition": f"attachment; filename=Tea_Stock_{datetime.now().strftime('%Y%m%d')}.csv"})

# --- 4. 前端介面 ---

@app.get("/", response_class=HTMLResponse)
async def index():
    return """
<!DOCTYPE html>
<html lang="zh-TW">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>茶葉進銷存整合系統 Pro v2.2</title>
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
            #print-section { 
                display: block !important; 
                position: absolute; 
                left: 0; 
                top: 0; 
                width: 100%; 
                margin: 0; 
                padding: 40px; 
                background: white !important;
            }
            .no-print { display: none !important; }
        }
    </style>
</head>
<body class="p-4 md:p-8 text-slate-800">
    <!-- 1. 列印專用隱藏區塊 -->
    <div id="print-section" style="display: none;">
        <div class="border-b-4 border-slate-900 pb-4 mb-6 flex justify-between items-end">
            <div>
                <h1 class="text-3xl font-black mb-1">茶葉交易單據</h1>
                <p class="text-sm text-slate-500 italic">系統正式輸出單據 (含貨架位址)</p>
            </div>
            <div class="text-right font-bold">
                <h2 id="print-order-id" class="text-xl font-black font-mono tracking-tighter">SO-XXXX</h2>
                <p id="print-date" class="text-sm">日期: 2025-01-18</p>
            </div>
        </div>
        <div class="grid grid-cols-2 gap-8 mb-8 text-sm">
            <div class="border-l-4 border-slate-200 pl-4">
                <p class="text-[10px] font-black text-slate-400 uppercase mb-1">往來對象資訊</p>
                <p id="print-entity-name" class="text-lg font-black"></p>
                <p id="print-entity-phone"></p>
                <p id="print-entity-address" class="text-xs text-slate-500"></p>
            </div>
            <div class="text-right">
                <p class="text-[10px] font-black text-slate-400 uppercase mb-1">單據性質</p>
                <p id="print-order-type" class="text-lg font-black"></p>
                <p id="print-order-status" class="font-black text-red-600 uppercase tracking-widest"></p>
            </div>
        </div>
        <table class="w-full text-left mb-10 border-collapse text-sm">
            <thead>
                <tr class="border-b-2 border-slate-900 bg-slate-50">
                    <th class="py-3 px-2 text-xs font-black uppercase">位址</th>
                    <th class="py-3 px-2 text-xs font-black uppercase">貨號/品項</th>
                    <th class="py-3 px-2 text-right text-xs font-black uppercase">數量</th>
                    <th class="py-3 px-2 text-right text-xs font-black uppercase">單價</th>
                    <th class="py-3 px-2 text-right text-xs font-black uppercase">小計</th>
                </tr>
            </thead>
            <tbody id="print-items-body"></tbody>
            <tfoot>
                <tr class="border-t-2 border-slate-900 font-black">
                    <td colspan="4" class="py-4 px-2 text-right text-sm">合計總額 (TWD)</td>
                    <td id="print-total" class="py-4 px-2 text-right text-2xl font-black font-mono"></td>
                </tr>
            </tfoot>
        </table>
        <div class="text-xs text-slate-400 mt-20 flex justify-between px-2">
            <p class="border-t border-slate-300 pt-2 px-8 italic">經手人簽章</p>
            <p class="border-t border-slate-300 pt-2 px-8 italic">客戶/廠商簽章</p>
        </div>
    </div>

    <!-- 2. 主介面內容 -->
    <div class="max-w-7xl mx-auto no-print">
        <header class="flex flex-col lg:flex-row justify-between items-center mb-8 border-b-2 border-green-600 pb-6 gap-4">
            <h1 class="text-4xl font-black text-green-900 tracking-tighter">🍃 茶葉進銷存 <span class="text-xs font-normal text-slate-400 block lg:inline lg:ml-2 italic uppercase">Master Pro v2.2</span></h1>
            <div class="flex flex-wrap items-center justify-center gap-3">
                <input type="text" id="search-input" oninput="handleSearch(event)" placeholder="搜尋品名、SKU、貨架(A01)..." 
                       class="md:w-64 border-2 border-white rounded-2xl px-5 py-3 focus:border-green-500 outline-none transition shadow-inner bg-white/50 backdrop-blur-sm">
                <button onclick="openNewOrderModal()" class="bg-indigo-600 text-white px-6 py-3 rounded-2xl hover:bg-indigo-700 shadow-xl transition-all font-black flex items-center gap-2">📦 開立單據</button>
                <button onclick="showModal('history-modal')" class="bg-white text-slate-600 px-5 py-3 rounded-2xl border-2 border-slate-200 font-bold hover:bg-slate-50 transition-all">📑 單據歷史</button>
                <button onclick="openTransformModal()" class="bg-blue-500 text-white px-5 py-3 rounded-2xl font-bold shadow-md">🧪 加工分裝</button>
                <button onclick="showModal('report-modal')" class="bg-amber-500 text-white px-5 py-3 rounded-2xl font-bold shadow-md">📊 分析</button>
                <button onclick="showModal('entity-modal')" class="bg-white text-indigo-600 px-5 py-3 rounded-2xl border-2 border-indigo-100 font-bold">👥 對象</button>
                <button onclick="showModal('add-product-modal')" class="bg-green-600 text-white px-5 py-3 rounded-2xl font-bold shadow-md">＋ 新增</button>
            </div>
        </header>

        <!-- 儀表板 -->
        <div class="grid grid-cols-1 md:grid-cols-3 gap-6 mb-10 text-center">
            <div class="bg-white p-6 rounded-[2rem] card-shadow border-l-8 border-indigo-500">
                <p class="text-[10px] font-black text-slate-400 uppercase tracking-widest mb-1">庫存總資產</p>
                <p class="text-4xl font-black text-slate-800" id="stat-total-value">$0</p>
            </div>
            <div class="bg-white p-6 rounded-[2rem] card-shadow border-l-8 border-green-50">
                <p class="text-[10px] font-black text-slate-400 uppercase tracking-widest mb-1">管理品項 SKU</p>
                <p class="text-4xl font-black text-slate-800" id="stat-total-items">0</p>
            </div>
            <div class="bg-white p-6 rounded-[2rem] card-shadow border-l-8 border-red-500">
                <p class="text-[10px] font-black text-slate-400 uppercase tracking-widest mb-1">庫存不足提醒</p>
                <p class="text-4xl font-black text-red-600" id="stat-low-stock">0</p>
            </div>
        </div>

        <div id="product-list" class="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-8"></div>
    </div>

    <!-- 3. 單據歷史管理 Modal -->
    <div id="history-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 backdrop-blur-md no-print">
        <div class="bg-white rounded-[3rem] p-10 w-full max-w-6xl shadow-2xl flex flex-col max-h-[90vh]">
            <div class="flex justify-between items-center mb-8 border-b pb-4">
                <h2 class="text-3xl font-black text-slate-800 tracking-tighter italic">📑 單據管理中心</h2>
                <button onclick="closeModal('history-modal')" class="text-slate-400 text-4xl">&times;</button>
            </div>
            <div class="flex-1 overflow-y-auto custom-scrollbar">
                <table class="w-full text-left font-bold border-collapse">
                    <thead>
                        <tr class="border-b-2 border-slate-100 text-slate-400 uppercase tracking-widest text-sm bg-slate-50">
                            <th class="py-5 px-4">日期</th><th>單號</th><th>性質</th><th>往來對象</th><th class="text-right">總額</th><th>狀態</th><th class="text-center">操作</th>
                        </tr>
                    </thead>
                    <tbody id="history-table-body" class="text-sm text-slate-600 font-bold"></tbody>
                </table>
            </div>
        </div>
    </div>

    <!-- 4. 單據開立/編輯 Modal -->
    <div id="order-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 backdrop-blur-md no-print">
        <div class="bg-white rounded-[3rem] p-10 w-full max-w-5xl shadow-2xl flex flex-col max-h-[90vh]">
            <div class="flex justify-between items-center mb-8 border-b pb-4">
                <h2 id="order-modal-title" class="text-3xl font-black text-indigo-900 italic">📦 開立交易單據</h2>
                <button onclick="closeModal('order-modal')" class="text-slate-400 text-4xl">&times;</button>
            </div>
            <div class="grid grid-cols-1 lg:grid-cols-12 gap-10 overflow-hidden text-sm">
                <div class="lg:col-span-4 space-y-6">
                    <input type="hidden" id="editing-order-id">
                    <div><label class="block text-xs font-black text-slate-400 mb-1 uppercase tracking-widest">單據類型</label><select id="order-type" class="w-full border-2 p-3 rounded-xl font-bold bg-slate-50" onchange="refreshOrderEntities()"><option value="OUT">🛒 銷貨 (出庫)</option><option value="IN">🌿 進貨 (入庫)</option></select></div>
                    <div><label class="block text-xs font-black text-indigo-400 mb-1 uppercase tracking-widest">往來對象</label><select id="order-entity" class="w-full border-2 p-3 rounded-xl font-bold bg-white"></select></div>
                    <div><label class="block text-xs font-black text-slate-400 mb-1 uppercase tracking-widest">選取產品</label><select id="order-product-select" class="w-full border-2 p-3 rounded-xl font-bold mb-3 bg-white"></select><button onclick="addToCart()" class="w-full bg-indigo-50 text-indigo-600 py-3 rounded-xl font-black shadow-sm">+ 加入清單</button></div>
                </div>
                <div class="lg:col-span-8 flex flex-col bg-slate-50 rounded-[2.5rem] p-6 border border-slate-100 overflow-hidden shadow-inner">
                    <div id="cart-items" class="flex-1 overflow-y-auto space-y-3 p-2 custom-scrollbar"></div>
                    <div class="mt-4 pt-4 border-t-2 border-white border-dashed text-right">
                        <span class="text-slate-400 font-bold mr-4">合計總額 (TWD)</span><span class="text-4xl font-black text-indigo-600 font-mono" id="cart-total">$0</span>
                        <button onclick="submitOrder()" id="order-submit-btn" class="w-full mt-6 bg-green-600 text-white py-5 rounded-2xl font-black text-xl shadow-xl hover:bg-green-700 transition-all active:scale-95">確認過帳並列印</button>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <!-- 5. 產品新增/編輯 Modal -->
    <div id="add-product-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 no-print">
        <div class="bg-white rounded-[2.5rem] p-10 w-full max-w-lg shadow-2xl overflow-y-auto max-h-[90vh] text-sm font-bold">
            <h2 id="product-modal-title" class="text-3xl font-black mb-6 text-green-900 border-b-4 border-green-50 pb-3 italic">茶品檔案維護</h2>
            <form id="add-product-form" onsubmit="handleAddProduct(event)" class="grid grid-cols-2 gap-4">
                <input type="hidden" id="edit-id">
                <div class="col-span-2"><label class="text-xs font-bold text-slate-400 uppercase tracking-widest">性質類別</label><select id="new-prod-type" class="w-full border-b-2 p-2 font-black focus:border-green-600 outline-none"><option value="成品">📦 分裝成品</option><option value="原料">🌿 原料散茶</option></select></div>
                <div class="col-span-2"><label class="text-xs font-bold text-slate-400 uppercase tracking-widest">產品全名</label><input type="text" id="new-name" required class="w-full border-b-2 p-2 text-xl font-black outline-none focus:border-green-600"></div>
                <div><label class="text-xs font-bold text-slate-400 uppercase tracking-widest">SKU 貨號</label><input type="text" id="new-sku" required class="w-full border-b-2 p-2 font-mono outline-none"></div>
                
                <!-- 貨架位址 -->
                <div class="col-span-2 bg-blue-50 p-4 rounded-2xl border border-blue-100">
                    <label class="block text-xs font-black text-blue-600 uppercase mb-2 tracking-widest">📦 貨架位址設定 (排 A-Z + 格 01-10)</label>
                    <div class="grid grid-cols-2 gap-4">
                        <select id="shelf-row" class="border-b-2 border-blue-200 bg-transparent p-2 font-black"></select>
                        <select id="shelf-slot" class="border-b-2 border-blue-200 bg-transparent p-2 font-black"></select>
                    </div>
                </div>

                <div><label class="text-xs font-bold text-slate-400 uppercase tracking-widest">茶種</label><select id="new-category" class="w-full border-b-2 p-2 outline-none font-bold"><option>烏龍茶</option><option>普洱茶</option><option>紅茶</option><option>綠茶</option><option>白茶</option><option>其他</option></select></div>
                <div><label class="text-xs font-bold text-slate-400 uppercase tracking-widest">產地</label><select id="new-origin" class="w-full border-b-2 p-2 outline-none font-bold"><option>阿里山</option><option>杉林溪</option><option>梨山</option><option>鹿谷</option><option>雲南</option><option>福建</option><option>其他</option></select></div>
                <div><label class="text-xs font-bold text-slate-400 uppercase tracking-widest">年份</label><input type="number" id="new-vintage" value="2025" class="w-full border-b-2 p-2 font-bold font-mono"></div>
                <div><label class="text-xs font-bold text-slate-400 uppercase tracking-widest">單位</label><select id="new-unit" class="w-full border-b-2 p-2 outline-none font-bold"><option value="餅">餅</option><option value="磚">磚</option><option value="包">包</option><option value="kg">kg</option><option value="g">g</option></select></div>
                <div><label class="text-xs font-bold text-indigo-500 uppercase tracking-widest">建議售價</label><input type="number" id="new-price" value="0" class="w-full border-b-2 p-2 font-black text-indigo-600 font-mono"></div>
                <div><label class="text-xs font-bold text-red-400 uppercase tracking-widest">安全庫存</label><input type="number" id="new-safe-stock" value="10" class="w-full border-b-2 p-2 font-black font-mono"></div>
                <div class="col-span-2 flex justify-end mt-8 gap-3"><button type="button" onclick="closeModal('add-product-modal')" class="text-slate-400 font-bold px-4">取消</button><button type="submit" id="product-submit-btn" class="bg-green-600 text-white px-10 py-3 rounded-xl font-black shadow-lg">完成存檔</button></div>
            </form>
        </div>
    </div>

    <!-- 6. 稽核紀錄 Modal -->
    <div id="log-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 no-print">
        <div class="bg-white rounded-[3rem] shadow-2xl w-full max-w-6xl max-h-[85vh] overflow-hidden flex flex-col">
            <div class="p-8 border-b flex justify-between items-center bg-slate-50"><h2 id="log-modal-title" class="text-2xl font-black text-slate-800 tracking-tighter italic">商品異動稽核日誌</h2><button onclick="closeModal('log-modal')" class="text-slate-400 text-4xl">&times;</button></div>
            <div class="p-6 overflow-y-auto flex-1 custom-scrollbar">
                <table class="w-full text-left font-bold text-sm border-collapse">
                    <thead>
                        <tr class="border-b-2 border-slate-100 text-slate-400 uppercase tracking-widest bg-slate-50">
                            <th class="py-5 px-3">發生時間</th><th>類型</th><th>往來對象</th><th>單據</th><th class="text-right">變動量</th><th class="text-right">結存庫存</th><th class="text-right">單價</th><th>原因備註</th>
                        </tr>
                    </thead>
                    <tbody id="log-table-body" class="text-slate-700"></tbody>
                </table>
            </div>
        </div>
    </div>

    <!-- 其餘報表、對象、分裝 Modal (略，功能保留) -->
    <div id="report-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 no-print"><div class="bg-white rounded-[2.5rem] p-10 w-full max-w-5xl shadow-2xl overflow-y-auto max-h-[90vh]"><div class="flex justify-between items-center mb-8 border-b pb-4"><h2 class="text-3xl font-black">📊 數據分析</h2><button onclick="closeModal('report-modal')" class="text-slate-400 text-4xl">&times;</button></div><div class="grid grid-cols-1 lg:grid-cols-2 gap-10"><div><canvas id="distributionChart"></canvas></div><div id="profit-list" class="space-y-4"></div></div><div class="mt-8 text-center"><button onclick="window.location.href='/api/export/inventory'" class="bg-slate-800 text-white px-10 py-4 rounded-xl font-black shadow-lg">匯出 CSV 盤點清單</button></div></div></div>
    <div id="entity-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 no-print"><div class="bg-white rounded-[2.5rem] p-10 w-full max-w-4xl shadow-2xl flex flex-col max-h-[85vh] text-sm"><div class="flex justify-between items-center mb-6 border-b pb-4"><h2 class="text-2xl font-black text-indigo-900 tracking-tighter italic">👥 往來對象管理</h2><button onclick="closeModal('entity-modal')" class="text-slate-400 text-4xl">&times;</button></div><div class="grid grid-cols-1 lg:grid-cols-3 gap-8 overflow-hidden"><div class="bg-slate-50 p-6 rounded-3xl border border-slate-100 shadow-inner"><h3 class="font-bold mb-4">新增對象</h3><form onsubmit="handleEntityAdd(event)" class="space-y-4"><select id="ent-type" class="w-full border p-3 rounded-xl font-bold bg-white"><option value="SUPPLIER">🌿 供應商</option><option value="CUSTOMER">🛒 客戶</option></select><input type="text" id="ent-name" required placeholder="名稱" class="w-full border p-3 rounded-xl"><input type="text" id="ent-contact" placeholder="聯絡人" class="w-full border p-3 rounded-xl"><input type="text" id="ent-phone" placeholder="電話" class="w-full border p-3 rounded-xl"><input type="text" id="ent-address" placeholder="地址" class="w-full border p-3 rounded-xl"><button type="submit" class="w-full bg-indigo-600 text-white py-3 rounded-xl font-bold shadow-lg">建立對象</button></form></div><div class="lg:col-span-2 overflow-y-auto custom-scrollbar"><table class="w-full text-left font-bold border-collapse"><thead class="sticky top-0 bg-white border-b"><tr class="text-slate-400"><th class="py-3">類型</th><th>名稱</th><th>聯絡人</th><th>電話</th></tr></thead><tbody id="entity-table-body"></tbody></table></div></div></div></div>
    <div id="transform-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 backdrop-blur-sm no-print"><div class="bg-white rounded-[2.5rem] p-10 w-full max-w-2xl shadow-2xl text-sm font-bold"><h2 class="text-2xl font-black text-indigo-900 border-b-4 border-indigo-50 pb-3 mb-6 italic">🧪 茶品分裝加工</h2><form onsubmit="handleTransform(event)" class="space-y-6"><div class="grid grid-cols-2 gap-6"><div class="bg-red-50 p-6 rounded-3xl border border-red-100 text-center"><label class="block text-xs font-black text-red-700 mb-2 uppercase">消耗原料</label><select id="trans-source-id" required class="w-full border p-2 rounded-xl mb-4 font-bold" onchange="updateTransUnit('source')"></select><input type="number" id="trans-source-qty" step="0.01" required placeholder="重量" class="w-full border p-2 rounded-xl font-black text-center shadow-inner"><span id="trans-source-unit" class="text-[10px] text-red-400 font-black block mt-2"></span></div><div class="bg-green-50 p-6 rounded-3xl border border-green-100 text-center"><label class="block text-xs font-black text-green-700 mb-2 uppercase">產出目標</label><select id="trans-target-id" required class="w-full border p-2 rounded-xl mb-4 font-bold" onchange="updateTransUnit('target')"></select><input type="number" id="trans-target-qty" step="0.01" required placeholder="數量" class="w-full border p-2 rounded-xl font-black text-center shadow-inner"><span id="trans-target-unit" class="text-[10px] text-green-400 font-black block mt-2"></span></div></div><div class="flex justify-end gap-3"><button type="button" onclick="closeModal('transform-modal')" class="text-slate-400 font-bold px-4">取消</button><button type="submit" class="bg-indigo-600 text-white px-12 py-3 rounded-xl font-black shadow-lg">執行分裝</button></div></form></div></div>

    <script>
        let allProducts = []; let allEntities = []; let orderCart = []; let distChart = null;

        async function init() { 
            setupShelfSelectors();
            await fetchEntities(); 
            await fetchProducts(); 
        }

        function setupShelfSelectors() {
            const rowSel = document.getElementById('shelf-row');
            const slotSel = document.getElementById('shelf-slot');
            if (!rowSel) return;
            rowSel.innerHTML = ""; slotSel.innerHTML = "";
            for (let i = 0; i < 26; i++) {
                const char = String.fromCharCode(65 + i);
                rowSel.innerHTML += `<option value="${char}">第 ${char} 排 (Row)</option>`;
            }
            for (let i = 1; i <= 10; i++) {
                const num = i.toString().padStart(2, '0');
                slotSel.innerHTML += `<option value="${num}">第 ${num} 格 (Slot)</option>`;
            }
        }

        async function fetchProducts() {
            const res = await fetch('/api/products'); allProducts = await res.json();
            renderProducts(allProducts); renderProductSelects(); fetchStats();
        }

        async function fetchEntities() {
            const res = await fetch('/api/entities'); allEntities = await res.json();
            document.getElementById('entity-table-body').innerHTML = allEntities.map(e => `
                <tr class="border-b border-slate-50 hover:bg-slate-50 transition">
                    <td class="py-4 px-1"><span class="${e.type === 'SUPPLIER' ? 'bg-orange-100 text-orange-600' : 'bg-blue-100 text-blue-600'} px-3 py-1 rounded-lg text-[10px] font-black">${e.type === 'SUPPLIER' ? '供應商' : '客戶'}</span></td>
                    <td class="font-bold text-slate-700">${e.name}</td>
                    <td class="text-slate-500 font-bold">${e.contact_person || '-'}</td>
                    <td class="font-mono text-slate-400 font-bold">${e.phone || '-'}</td>
                </tr>`).join('');
            refreshOrderEntities();
        }

        async function fetchStats() {
            const res = await fetch('/api/stats'); const data = await res.json();
            document.getElementById('stat-total-value').innerText = `$${data.total_value.toLocaleString()}`;
            document.getElementById('stat-total-items').innerText = data.total_items;
            document.getElementById('stat-low-stock').innerText = data.low_stock_count;
            updateCharts(data);
        }

        function updateCharts(data) {
            const ctx = document.getElementById('distributionChart')?.getContext('2d'); if (!ctx) return;
            if (distChart) distChart.destroy();
            distChart = new Chart(ctx, {
                type: 'doughnut', data: { labels: data.distribution.map(d => d.name), datasets: [{ data: data.distribution.map(d => d.value), backgroundColor: ['#10b981','#6366f1','#f59e0b','#ef4444','#8b5cf6','#ec4899'] }] },
                options: { plugins: { legend: { position: 'bottom', labels: { font: { weight: 'bold' } } } } }
            });
            const sorted = [...allProducts].filter(p => p.prod_type === '成品').map(p => ({...p, margin: p.price - p.avg_cost})).sort((a,b) => b.margin - a.margin).slice(0, 5);
            document.getElementById('profit-list').innerHTML = sorted.map(p => `<div class="bg-white p-4 rounded-2xl shadow-sm border border-slate-100 flex justify-between items-center"><div><p class="text-[10px] font-black text-slate-300">#${p.sku}</p><p class="font-black text-sm text-slate-700">${p.name}</p></div><p class="text-lg font-black text-green-700 font-mono font-bold">$${p.margin.toFixed(1)}</p></div>`).join('') || '<p class="text-center opacity-30 italic">分析數據中</p>';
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
                                    <span class="bg-indigo-600 text-white px-3 py-1 rounded-xl text-[10px] font-black border uppercase shadow-sm tracking-widest font-mono">${p.location || 'N/A'}</span>
                                </div>
                                <h3 class="text-2xl font-black text-slate-900 mt-2 group-hover:text-green-800 transition tracking-tighter">${p.name}</h3>
                                <p class="text-xs text-slate-400 font-bold mt-1 uppercase italic">${p.category} · ${p.vintage}年 · ${p.origin}</p>
                            </div>
                        </div>
                        <div class="grid grid-cols-2 gap-4 bg-slate-50 p-6 rounded-[2rem] border mb-4 shadow-inner">
                            <div><p class="text-[9px] font-black text-slate-400 uppercase tracking-widest">現有庫存量</p><p class="text-3xl font-black font-mono ${low?'text-red-600':'text-slate-800'}">${p.current_stock.toLocaleString()}<span class="text-xs font-normal opacity-40 ml-1 italic font-sans">${p.base_unit}</span></p></div>
                            <div class="text-right border-l pl-5 border-slate-200"><p class="text-[9px] font-black text-slate-400 uppercase tracking-widest">平均成本</p><p class="text-xl font-mono font-black text-indigo-700 tracking-tighter">$${p.avg_cost.toFixed(1)}</p></div>
                        </div>
                        
                        <div class="flex gap-2 mb-4">
                            <button onclick="quickOrder(${p.id}, 'IN')" class="flex-1 bg-green-50 text-green-600 py-2.5 rounded-xl font-black text-xs hover:bg-green-600 hover:text-white transition-all shadow-sm">快速進貨</button>
                            <button onclick="quickOrder(${p.id}, 'OUT')" class="flex-1 bg-red-50 text-red-600 py-2.5 rounded-xl font-black text-xs hover:bg-red-600 hover:text-white transition-all shadow-sm">快速銷貨</button>
                        </div>
                    </div>
                    <div class="flex flex-col gap-2 pt-2 border-t border-dashed border-slate-100">
                        <button onclick="openEditModal(${p.id})" class="w-full text-sm font-black text-indigo-400 hover:text-indigo-600 text-left transition-all active:scale-95 uppercase tracking-widest">✏️ 編輯茶品資料 (艙位)</button>
                        <button onclick="viewLogs(${p.id}, '${p.name}')" class="w-full text-sm font-black text-slate-400 hover:text-green-600 text-left transition-all active:scale-95 uppercase tracking-widest italic">🔍 檢視稽核明細</button>
                    </div>
                </div>`;
            }).join('');
        }

        function quickOrder(pid, type) {
            document.getElementById('editing-order-id').value = '';
            orderCart = []; 
            const prod = allProducts.find(x => x.id == pid);
            orderCart.push({ product_id: prod.id, name: prod.name, sku: prod.sku, unit: prod.base_unit, qty: 1, unit_price: prod.price || 0 });
            document.getElementById('order-type').value = type;
            refreshOrderEntities();
            renderCart();
            showModal('order-modal');
        }

        async function refreshOrderHistory() {
            const res = await fetch('/api/orders'); const data = await res.json();
            document.getElementById('history-table-body').innerHTML = data.map(o => `
                <tr class="border-b border-slate-50 hover:bg-slate-50 transition">
                    <td class="py-6 px-4 font-mono text-[10px] text-slate-400 font-bold tracking-tighter">${new Date(o.created_at).toLocaleString()}</td>
                    <td class="font-mono text-indigo-600 font-black tracking-tighter text-sm">${o.id}</td>
                    <td><span class="px-3 py-1 rounded-lg text-[10px] font-black tracking-widest ${o.type==='IN'?'bg-orange-100 text-orange-600 border border-orange-200':'bg-blue-100 text-blue-600 border border-blue-200'}">${o.type==='IN'?'進貨單':'銷貨單'}</span></td>
                    <td class="font-black text-slate-700 text-sm">${o.entity_name || '未指定'}</td>
                    <td class="text-right font-black font-mono text-indigo-700 px-4 text-lg font-bold font-mono">$${o.total_amount.toLocaleString()}</td>
                    <td><span class="px-2 py-1 rounded text-[10px] font-black tracking-widest ${o.status==='ACTIVE'?'text-green-500':'text-red-400 line-through opacity-50'}">${o.status==='ACTIVE'?'有效':'作廢'}</span></td>
                    <td class="text-center flex justify-center gap-2 py-4">
                        <button onclick="printOrder('${o.id}')" class="bg-white border-2 border-slate-100 hover:border-slate-300 p-2 rounded-xl shadow-sm transition-all" title="列印 PDF">🖨️</button>
                        ${o.status==='ACTIVE' ? `<button onclick="editOrder('${o.id}')" class="bg-indigo-50 text-indigo-600 p-2 rounded-xl border border-indigo-100 hover:bg-indigo-600 hover:text-white transition-all" title="編輯單據">✏️</button>` : ''}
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
            document.getElementById('print-order-status').innerText = o.status === 'VOIDED' ? '[ 已作廢 ]' : '';
            document.getElementById('print-items-body').innerHTML = items.map(i => `
                <tr class="border-b border-slate-100"><td class="py-4 px-2 font-mono text-indigo-600 font-black">${i.shelf_location || '--'}</td><td class="py-4 px-2 font-black">${i.product_name}<br><span class="text-[10px] text-slate-400 font-normal">#${i.product_sku} · ${i.vintage}年 · ${i.origin}</span></td><td class="py-4 px-2 text-right font-black font-mono">${i.qty}</td><td class="py-4 px-2 text-right font-bold italic opacity-50">${i.base_unit}</td><td class="py-4 px-2 text-right font-mono tracking-tighter text-sm font-bold">$${i.unit_price.toFixed(1)}</td><td class="py-4 px-2 text-right font-mono font-black text-lg">$${(i.qty * i.unit_price).toFixed(1)}</td></tr>`).join('');
            document.getElementById('print-total').innerText = '$' + o.total_amount.toLocaleString();
            const ps = document.getElementById('print-section'); ps.style.display = 'block'; window.print(); ps.style.display = 'none';
        }

        function showModal(id) { document.getElementById(id).classList.remove('hidden'); if(id==='history-modal') refreshOrderHistory(); }
        function closeModal(id) { 
            document.getElementById(id).classList.add('hidden'); 
            if(id==='order-modal') { 
                orderCart = []; document.getElementById('editing-order-id').value = ''; 
                document.getElementById('order-modal-title').innerText = "📦 開立交易單據";
                document.getElementById('order-submit-btn').innerText = "確認過帳並列印";
                document.getElementById('order-type').disabled = false;
            }
            if(id==='add-product-modal') {
                document.getElementById('add-product-form').reset();
                document.getElementById('edit-id').value = '';
                document.getElementById('product-modal-title').innerText = "茶品資料管理";
                setupShelfSelectors();
            }
        }

        async function openNewOrderModal() {
            document.getElementById('editing-order-id').value = '';
            orderCart = []; renderCart();
            showModal('order-modal');
        }

        async function editOrder(orderId) {
            const res = await fetch(`/api/orders/${orderId}`); const data = await res.json();
            const o = data.order; const items = data.items;
            document.getElementById('editing-order-id').value = orderId;
            document.getElementById('order-modal-title').innerText = `✏️ 修改單據 ${orderId}`;
            document.getElementById('order-submit-btn').innerText = "儲存修改並更新庫存";
            document.getElementById('order-type').value = o.type;
            document.getElementById('order-type').disabled = true;
            refreshOrderEntities();
            document.getElementById('order-entity').value = o.entity_id;
            orderCart = items.map(i => ({ product_id: i.product_id, name: i.product_name, sku: i.product_sku, unit: i.base_unit, qty: i.qty, unit_price: i.unit_price }));
            renderCart(); closeModal('history-modal'); showModal('order-modal');
        }

        async function handleAddProduct(e) {
            e.preventDefault(); const id = document.getElementById('edit-id').value;
            const loc = document.getElementById('shelf-row').value + document.getElementById('shelf-slot').value;
            const data = { 
                sku: document.getElementById('new-sku').value, name: document.getElementById('new-name').value, 
                category: document.getElementById('new-category').value, origin: document.getElementById('new-origin').value, 
                vintage: parseInt(document.getElementById('new-vintage').value || 2025), base_unit: document.getElementById('new-unit').value, 
                price: parseFloat(document.getElementById('new-price').value || 0), location: loc, 
                safe_stock: parseFloat(document.getElementById('new-safe-stock').value || 10), prod_type: document.getElementById('new-prod-type').value 
            };
            const res = await fetch(id ? `/api/products/${id}` : '/api/products', { method: id ? 'PUT' : 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data) });
            if (res.ok) { fetchProducts(); closeModal('add-product-modal'); }
        }

        function openEditModal(id) {
            const p = allProducts.find(x => x.id == id);
            document.getElementById('edit-id').value = p.id; 
            document.getElementById('new-name').value = p.name;
            document.getElementById('new-sku').value = p.sku; 
            document.getElementById('new-unit').value = p.base_unit;
            document.getElementById('new-price').value = p.price; 
            document.getElementById('new-safe-stock').value = p.safe_stock;
            document.getElementById('new-prod-type').value = p.prod_type; 
            document.getElementById('new-category').value = p.category;
            document.getElementById('new-origin').value = p.origin; 
            document.getElementById('new-vintage').value = p.vintage;
            if(p.location && p.location.length >= 3) {
                document.getElementById('shelf-row').value = p.location.substring(0, 1);
                document.getElementById('shelf-slot').value = p.location.substring(1);
            }
            document.getElementById('product-modal-title').innerText = "✏️ 編輯茶品資料 (修改艙位)"; 
            showModal('add-product-modal');
        }

        async function deleteProduct(id, name) { if(!confirm(`確定要刪除 [${name}] 嗎？`)) return; const res = await fetch(`/api/products/${id}`, { method: 'DELETE' }); if (!res.ok) alert("已有歷史交易連結，不可刪除品項。"); else fetchProducts(); }

        function refreshOrderEntities() {
            const type = document.getElementById('order-type').value;
            const targetType = type === 'IN' ? 'SUPPLIER' : 'CUSTOMER';
            const select = document.getElementById('order-entity');
            if (select) {
                select.innerHTML = allEntities.filter(e => e.type === targetType).map(e => `<option value="${e.id}">${e.name}</option>`).join('') || '<option value="">請先建立對象</option>';
            }
        }

        function renderProductSelects() {
            const select = document.getElementById('order-product-select');
            if (!select) return;
            select.innerHTML = '<option value="">選取茶品...</option>' + allProducts.map(p => `<option value="${p.id}">${p.sku} - ${p.name} (存: ${p.current_stock})</option>`).join('');
            document.getElementById('trans-source-id').innerHTML = '<option value="">原料來源...</option>' + allProducts.filter(p => p.prod_type==='原料').map(p => `<option value="${p.id}" data-unit="${p.base_unit}">${p.sku} - ${p.name}</option>`).join('');
            document.getElementById('trans-target-id').innerHTML = '<option value="">成品目標...</option>' + allProducts.filter(p => p.prod_type==='成品').map(p => `<option value="${p.id}" data-unit="${p.base_unit}">${p.sku} - ${p.name}</option>`).join('');
        }

        function addToCart() {
            const pid = document.getElementById('order-product-select').value;
            if (!pid || orderCart.find(x => x.product_id == pid)) return;
            const p = allProducts.find(x => x.id == pid);
            orderCart.push({ product_id: p.id, name: p.name, sku: p.sku, unit: p.base_unit, qty: 1, unit_price: p.price || 0 }); renderCart();
        }

        function renderCart() {
            let total = 0;
            document.getElementById('cart-items').innerHTML = orderCart.map(i => {
                total += i.qty * i.unit_price;
                return `<div class="bg-white p-5 rounded-[1.5rem] flex items-center gap-4 border border-slate-200 shadow-sm"><div class="flex-1 font-bold text-sm"><p class="text-[10px] text-slate-300 font-black">#${i.sku}</p><p class="tracking-tighter">${i.name}</p></div><input type="number" value="${i.qty}" onchange="updateCart(${i.product_id},'qty',this.value)" class="w-20 border rounded p-2 text-center font-bold font-mono"><span class="text-xs text-slate-400 font-bold">${i.unit}</span><input type="number" value="${i.unit_price}" onchange="updateCart(${i.product_id},'unit_price',this.value)" class="w-28 border rounded p-2 text-indigo-600 text-right font-black font-mono"><button onclick="orderCart=orderCart.filter(x=>x.product_id!=${i.product_id});renderCart();" class="text-red-300 hover:text-red-500 font-bold px-3 transition-all">✕</button></div>`;
            }).join('') || '<div class="text-center py-20 opacity-20 italic font-black text-2xl">單據清單目前空白</div>';
            document.getElementById('cart-total').innerText = `$${total.toLocaleString()}`;
        }

        function updateCart(id, f, v) { const i = orderCart.find(x => x.product_id == id); if(i) i[f] = parseFloat(v); renderCart(); }

        async function submitOrder() {
            if(orderCart.length===0) return;
            const editingId = document.getElementById('editing-order-id').value;
            const data = { type: document.getElementById('order-type').value, entity_id: parseInt(document.getElementById('order-entity').value), items: orderCart.map(x => ({product_id: x.product_id, qty: x.qty, unit_price: x.unit_price})), note: editingId ? "修改單據過帳" : "單據過帳" };
            const res = await fetch(editingId ? `/api/orders/${editingId}` : '/api/orders', { method: editingId ? 'PUT' : 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data) });
            if (res.ok) { alert(editingId ? "單據更新成功" : "單據已過帳並同步庫存"); orderCart = []; closeModal('order-modal'); fetchProducts(); } else { const err = await res.json(); alert(err.detail); }
        }

        async function voidOrder(id) { if(!confirm(`重大操作警告：確定要「作廢」單據 ${id} 嗎？`)) return; const res = await fetch(`/api/orders/${id}/void`, { method: 'POST' }); if (res.ok) { alert("沖銷成功"); refreshOrderHistory(); fetchProducts(); } }

        function openTransformModal() { renderProductSelects(); showModal('transform-modal'); }
        function updateTransUnit(t) { const s = document.getElementById(`trans-${t}-id`); document.getElementById(`trans-${t}-unit`).innerText = s.options[s.selectedIndex]?.dataset.unit || ''; }
        async function handleTransform(e) {
            e.preventDefault(); const data = { source_id: parseInt(document.getElementById('trans-source-id').value), target_id: parseInt(document.getElementById('trans-target-id').value), source_qty: parseFloat(document.getElementById('trans-source-qty').value), target_qty: parseFloat(document.getElementById('trans-target-qty').value), reason: "分裝加工" };
            const res = await fetch('/api/inventory/transform', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data) });
            if (res.ok) { closeModal('transform-modal'); fetchProducts(); }
        }

        async function handleEntityAdd(e) {
            e.preventDefault(); const data = { type: document.getElementById('ent-type').value, name: document.getElementById('ent-name').value, contact_person: document.getElementById('ent-contact').value, phone: document.getElementById('ent-phone').value, address: document.getElementById('ent-address').value };
            const res = await fetch('/api/entities', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data) });
            if(res.ok) { fetchEntities(); e.target.reset(); }
        }

        async function viewLogs(id, name) {
            const res = await fetch(`/api/logs/${id}`); const logs = await res.json();
            document.getElementById('log-modal-title').innerText = `${name} - 完整追蹤稽核日誌`;
            document.getElementById('log-table-body').innerHTML = logs.map(l => `
                <tr class="border-b border-slate-100 hover:bg-slate-50 transition">
                    <td class="py-5 px-3 font-mono text-sm text-slate-400 font-bold tracking-tighter">${new Date(l.timestamp).toLocaleString()}</td>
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
            Object.keys(btns).forEach(k => { document.getElementById(btns[k]).className = (k === type) ? "px-4 py-2 rounded-xl text-sm font-bold bg-green-600 text-white shadow-sm border border-green-700" : "px-4 py-2 rounded-xl text-sm font-bold text-slate-500 hover:bg-slate-50"; });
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
    uvicorn.run(app, host="0.0.0.0", port=8000)