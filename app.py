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
app = FastAPI(title="茶葉進銷存系統 (核心版)")
DB_FILE = "tea_inventory.db"

def init_db():
    """初始化 SQLite 資料庫與資料表"""
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    
    # 產品主檔 (含建議售價)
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
            price REAL DEFAULT 0, -- 建議售價
            location TEXT,
            safe_stock REAL DEFAULT 1000,
            prod_type TEXT DEFAULT '成品'
        )
    ''')

    # 往來對象主檔
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS entities (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            type TEXT, -- 'SUPPLIER' 或 'CUSTOMER'
            contact_person TEXT,
            phone TEXT,
            address TEXT
        )
    ''')
    
    # 庫存異動日誌
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS inventory_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER,
            entity_id INTEGER,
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
    
    # 自動遷移：確保欄位完整
    cursor.execute("PRAGMA table_info(inventory_logs)")
    columns = [column[1] for column in cursor.fetchall()]
    if 'entity_id' not in columns:
        cursor.execute("ALTER TABLE inventory_logs ADD COLUMN entity_id INTEGER")

    conn.commit()
    conn.close()

init_db()

# --- 2. 資料模型 ---
class ProductCreate(BaseModel):
    sku: str
    name: str
    category: str
    origin: str
    vintage: int
    base_unit: str
    price: float
    location: str
    safe_stock: float
    prod_type: str

class ProductUpdate(BaseModel):
    name: str
    category: str
    origin: str
    vintage: int
    safe_stock: float
    prod_type: str
    price: float # 建議售價

class EntityCreate(BaseModel):
    name: str
    type: str
    contact_person: Optional[str] = ""
    phone: Optional[str] = ""
    address: Optional[str] = ""

class InventoryChange(BaseModel):
    product_id: int
    entity_id: Optional[int] = None
    type: str 
    qty: float
    unit_price: float
    reason: str

class TransformRequest(BaseModel):
    source_id: int
    target_id: int
    source_qty: float
    target_qty: float
    reason: str

# --- 3. 後端邏輯核心 ---

@app.get("/api/stats")
def get_stats():
    """獲取儀表板與分析統計數據"""
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    # 1. 基礎統計
    cursor.execute("SELECT SUM(current_stock * avg_cost) FROM products")
    total_value = cursor.fetchone()[0] or 0
    cursor.execute("SELECT COUNT(*) FROM products")
    total_items = cursor.fetchone()[0] or 0
    cursor.execute("SELECT COUNT(*) FROM products WHERE current_stock <= safe_stock")
    low_stock_count = cursor.fetchone()[0] or 0
    
    # 2. 庫存價值分佈 (按茶種)
    cursor.execute("SELECT category, SUM(current_stock * avg_cost) as val FROM products GROUP BY category")
    distribution = []
    for row in cursor.fetchall():
        distribution.append({"name": row[0], "value": row[1]})
    
    conn.close()
    return {
        "total_value": round(total_value, 1),
        "total_items": total_items,
        "low_stock_count": low_stock_count,
        "distribution": distribution
    }

@app.get("/api/products")
def get_products():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM products ORDER BY prod_type DESC, id DESC")
    products = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return products

@app.get("/api/entities")
def get_entities(type: Optional[str] = None):
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    if type:
        cursor.execute("SELECT * FROM entities WHERE type = ? ORDER BY name", (type,))
    else:
        cursor.execute("SELECT * FROM entities ORDER BY type, name")
    entities = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return entities

@app.post("/api/entities")
def add_entity(ent: EntityCreate):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute("INSERT INTO entities (name, type, contact_person, phone, address) VALUES (?,?,?,?,?)",
                   (ent.name, ent.type, ent.contact_person, ent.phone, ent.address))
    conn.commit()
    conn.close()
    return {"status": "success"}

# --- 會計匯出功能 (補回) ---
@app.get("/api/export/inventory")
def export_inventory():
    """匯出庫存清單為 CSV (含 UTF-8 BOM 支援 Excel)"""
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute("""
        SELECT sku, name, prod_type, category, origin, vintage, 
               current_stock, base_unit, avg_cost, (current_stock * avg_cost) as total_value 
        FROM products
    """)
    rows = cursor.fetchall()
    
    output = io.StringIO()
    output.write('\ufeff') # 加入 BOM
    writer = csv.writer(output)
    writer.writerow(['貨號', '品名', '類型', '茶種', '產地', '年份', '庫存量', '單位', '平均成本', '總價值'])
    writer.writerows(rows)
    
    filename = f"Tea_Inventory_{datetime.now().strftime('%Y%m%d')}.csv"
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )

@app.put("/api/products/{product_id}")
def update_product(product_id: int, prod: ProductUpdate):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute("""
        UPDATE products 
        SET name=?, category=?, origin=?, vintage=?, safe_stock=?, prod_type=?, price=? 
        WHERE id=?
    """, (prod.name, prod.category, prod.origin, prod.vintage, prod.safe_stock, prod.prod_type, prod.price, product_id))
    conn.commit()
    conn.close()
    return {"status": "success"}

@app.delete("/api/products/{product_id}")
def delete_product(product_id: int):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM inventory_logs WHERE product_id = ?", (product_id,))
    if cursor.fetchone()[0] > 0:
        raise HTTPException(status_code=400, detail="此品項已有交易紀錄，不可刪除。")
    cursor.execute("DELETE FROM products WHERE id = ?", (product_id,))
    conn.commit()
    conn.close()
    return {"status": "success"}

@app.get("/api/logs/{product_id}")
def get_logs(product_id: int):
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("""
        SELECT l.*, p.base_unit, e.name as entity_name 
        FROM inventory_logs l
        JOIN products p ON l.product_id = p.id
        LEFT JOIN entities e ON l.entity_id = e.id
        WHERE l.product_id = ? 
        ORDER BY l.timestamp DESC
    """, (product_id,))
    logs = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return logs

@app.post("/api/inventory/change")
def change_inventory(change: InventoryChange):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute("SELECT current_stock, avg_cost FROM products WHERE id = ?", (change.product_id,))
    prod = cursor.fetchone()
    if not prod: raise HTTPException(status_code=404, detail="產品不存在")
    
    old_qty, old_avg_cost = prod
    if change.type == 'IN':
        new_qty = old_qty + change.qty
    elif change.type == 'OUT':
        if old_qty < change.qty: raise HTTPException(status_code=400, detail="庫存不足")
        new_qty = old_qty - change.qty
    else:
        new_qty = old_qty + change.qty
    
    new_avg_cost = old_avg_cost
    if change.type == 'IN' and new_qty > 0:
        total_value = (old_qty * old_avg_cost) + (change.qty * change.unit_price)
        new_avg_cost = total_value / new_qty
    
    cursor.execute("UPDATE products SET current_stock = ?, avg_cost = ? WHERE id = ?", (new_qty, new_avg_cost, change.product_id))
    cursor.execute("""
        INSERT INTO inventory_logs (product_id, entity_id, type, delta_qty, before_qty, after_qty, unit_price, reason)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (change.product_id, change.entity_id, change.type, change.qty, old_qty, new_qty, change.unit_price, change.reason))
    conn.commit()
    conn.close()
    return {"status": "success"}

@app.post("/api/inventory/transform")
def transform_inventory(req: TransformRequest):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute("SELECT current_stock, avg_cost, name FROM products WHERE id = ?", (req.source_id,))
    src = cursor.fetchone()
    if not src or src[0] < req.source_qty: raise HTTPException(status_code=400, detail="原料不足")
    
    src_old_qty, src_avg_cost, src_name = src
    cursor.execute("SELECT current_stock, avg_cost, name FROM products WHERE id = ?", (req.target_id,))
    tgt = cursor.fetchone()
    if not tgt: raise HTTPException(status_code=404, detail="目標不存在")
        
    tgt_old_qty, tgt_avg_cost, tgt_name = tgt
    total_cost_transferred = req.source_qty * src_avg_cost
    new_tgt_qty = tgt_old_qty + req.target_qty
    new_tgt_avg_cost = ((tgt_old_qty * tgt_avg_cost) + total_cost_transferred) / new_tgt_qty if new_tgt_qty > 0 else tgt_avg_cost
    
    cursor.execute("UPDATE products SET current_stock = ? WHERE id = ?", (src_old_qty - req.source_qty, req.source_id))
    cursor.execute("INSERT INTO inventory_logs (product_id, type, delta_qty, before_qty, after_qty, unit_price, reason) VALUES (?, '加工消耗', ?, ?, ?, ?, ?)",
                   (req.source_id, req.source_qty, src_old_qty, src_old_qty-req.source_qty, src_avg_cost, f"分裝至 {tgt_name}"))
    
    cursor.execute("UPDATE products SET current_stock = ?, avg_cost = ? WHERE id = ?", (new_tgt_qty, new_tgt_avg_cost, req.target_id))
    cursor.execute("INSERT INTO inventory_logs (product_id, type, delta_qty, before_qty, after_qty, unit_price, reason) VALUES (?, '加工產出', ?, ?, ?, ?, ?)",
                   (req.target_id, req.target_qty, tgt_old_qty, new_tgt_qty, total_cost_transferred/req.target_qty, f"由 {src_name} 分裝"))
    
    conn.commit()
    conn.close()
    return {"status": "success"}

@app.post("/api/products")
def add_product(prod: ProductCreate):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    try:
        cursor.execute("""
            INSERT INTO products (sku, name, category, origin, vintage, base_unit, price, location, safe_stock, prod_type)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (prod.sku, prod.name, prod.category, prod.origin, prod.vintage, prod.base_unit, prod.price, prod.location, prod.safe_stock, prod.prod_type))
        conn.commit()
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=400, detail="貨號 (SKU) 重複")
    finally:
        conn.close()
    return {"status": "success"}

# --- 4. 前端介面 ---

@app.get("/", response_class=HTMLResponse)
async def index():
    return """
<!DOCTYPE html>
<html lang="zh-TW">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>茶葉進銷存管理系統 Professional</title>
    <script src="https://cdn.tailwindcss.com"></script>
    <script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
    <style>
        @import url('https://fonts.googleapis.com/css2?family=Noto+Sans+TC:wght@300;400;700;900&display=swap');
        body { font-family: 'Noto Sans TC', sans-serif; background-color: #f8fafc; }
        .card-shadow { box-shadow: 0 20px 25px -5px rgba(0, 0, 0, 0.05), 0 10px 10px -5px rgba(0, 0, 0, 0.04); }
        .custom-scrollbar::-webkit-scrollbar { width: 6px; }
        .custom-scrollbar::-webkit-scrollbar-thumb { background-color: #cbd5e1; border-radius: 10px; }
        .tab-active { @apply border-green-600 text-green-700 bg-green-50; }
    </style>
</head>
<body class="p-4 md:p-8 text-slate-800">
    <div class="max-w-7xl mx-auto">
        <header class="flex flex-col lg:flex-row justify-between items-center mb-8 border-b-2 border-green-600 pb-6 gap-4">
            <h1 class="text-4xl font-black text-green-900 tracking-tighter">🍃 茶葉進銷存 <span class="text-xs font-normal text-slate-400 block lg:inline lg:ml-2 tracking-widest uppercase italic">Analytics v2.0.1</span></h1>
            <div class="flex flex-wrap items-center justify-center gap-3 w-full lg:w-auto">
                <button onclick="showModal('report-modal')" class="bg-amber-500 text-white px-5 py-3 rounded-2xl hover:bg-amber-600 shadow-lg transition-all font-bold flex items-center gap-2">
                    <svg class="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 19v-6a2 2 0 00-2-2H5a2 2 0 00-2 2v6a2 2 0 002 2h2a2 2 0 002-2zm0 0V9a2 2 0 012-2h2a2 2 0 012 2v10m-6 0a2 2 0 002 2h2a2 2 0 002-2m0 0V5a2 2 0 012-2h2a2 2 0 012 2v14a2 2 0 01-2 2h-2a2 2 0 01-2-2z"></path></svg>
                    數據分析
                </button>
                <div class="bg-white rounded-2xl p-1 flex shadow-sm border border-slate-100">
                    <button onclick="filterByType('all')" id="filter-all" class="px-4 py-2 rounded-xl text-sm font-bold bg-green-600 text-white transition">全部</button>
                    <button onclick="filterByType('原料')" id="filter-raw" class="px-4 py-2 rounded-xl text-sm font-bold text-slate-500 hover:bg-slate-50 transition">原料倉</button>
                    <button onclick="filterByType('成品')" id="filter-prod" class="px-4 py-2 rounded-xl text-sm font-bold text-slate-500 hover:bg-slate-50 transition">成品倉</button>
                </div>
                <button onclick="exportInventory()" class="bg-white text-slate-600 px-5 py-3 rounded-2xl border-2 border-slate-200 hover:border-slate-400 font-bold flex items-center gap-2 transition-all">
                    <svg class="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 16v1a2 2 0 002 2h12a2 2 0 002-2v-1m-4-4l-4 4m0 0l-4-4m4 4V4"></path></svg>
                    匯出 CSV
                </button>
                <button onclick="showModal('entity-modal')" class="bg-white text-indigo-600 px-5 py-3 rounded-2xl border-2 border-indigo-100 hover:border-indigo-400 font-bold">👥 往來對象</button>
                <button onclick="showModal('add-product-modal')" class="bg-green-600 text-white px-6 py-3 rounded-2xl hover:bg-green-700 shadow-lg font-bold">＋ 新增茶品</button>
            </div>
        </header>

        <!-- 儀表板數據 -->
        <div class="grid grid-cols-1 md:grid-cols-3 gap-6 mb-10">
            <div class="bg-white p-6 rounded-[2rem] card-shadow border-l-8 border-indigo-500 hover:scale-[1.02] transition-transform cursor-pointer" onclick="showModal('report-modal')">
                <p class="text-[10px] font-black text-slate-400 uppercase tracking-widest mb-1">庫存資產總值 (成本)</p>
                <p class="text-4xl font-black text-slate-800" id="stat-total-value">$0</p>
            </div>
            <div class="bg-white p-6 rounded-[2rem] card-shadow border-l-8 border-green-500 hover:scale-[1.02] transition-transform">
                <p class="text-[10px] font-black text-slate-400 uppercase tracking-widest mb-1">總管理 SKU 數</p>
                <p class="text-4xl font-black text-slate-800" id="stat-total-items">0</p>
            </div>
            <div class="bg-white p-6 rounded-[2rem] card-shadow border-l-8 border-red-500 hover:scale-[1.02] transition-transform">
                <p class="text-[10px] font-black text-slate-400 uppercase tracking-widest mb-1">庫存不足提醒</p>
                <p class="text-4xl font-black text-red-600" id="stat-low-stock">0</p>
            </div>
        </div>

        <div id="product-list" class="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-8"></div>
    </div>

    <!-- 彈窗：數據分析與經營報表 -->
    <div id="report-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 backdrop-blur-sm">
        <div class="bg-white rounded-[2.5rem] p-10 w-full max-w-5xl shadow-2xl overflow-y-auto max-h-[90vh]">
            <div class="flex justify-between items-center mb-8 border-b pb-4">
                <h2 class="text-3xl font-black text-slate-800">📊 庫存資產與經營分析</h2>
                <button onclick="closeModal('report-modal')" class="text-slate-400 hover:text-slate-600 text-4xl">&times;</button>
            </div>
            <div class="grid grid-cols-1 lg:grid-cols-2 gap-10">
                <div class="bg-slate-50 p-6 rounded-3xl">
                    <h3 class="font-black text-slate-600 mb-6 text-center uppercase tracking-widest">茶種資金分佈</h3>
                    <canvas id="distributionChart"></canvas>
                </div>
                <div class="bg-slate-50 p-6 rounded-3xl flex flex-col justify-center">
                    <h3 class="font-black text-slate-600 mb-6 text-center uppercase tracking-widest">獲利潛力分析 (Top 5)</h3>
                    <div id="profit-list" class="space-y-4"></div>
                </div>
            </div>
            <div class="mt-10 flex justify-center">
                <button onclick="exportInventory()" class="bg-slate-800 text-white px-8 py-4 rounded-2xl font-black shadow-xl hover:bg-black transition-all">
                    下載完整 CSV 盤點清單
                </button>
            </div>
        </div>
    </div>

    <!-- 彈窗：編輯茶品 -->
    <div id="edit-product-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 backdrop-blur-sm">
        <div class="bg-white rounded-[2.5rem] p-10 w-full max-w-lg shadow-2xl">
            <h2 class="text-2xl font-black mb-6 text-indigo-900 border-b-4 border-indigo-50 pb-3 italic">✏️ 修正茶品資料</h2>
            <form onsubmit="handleEditProduct(event)" class="grid grid-cols-2 gap-5">
                <input type="hidden" id="edit-id">
                <div class="col-span-2">
                    <label class="block text-xs font-bold text-slate-400 mb-1 uppercase tracking-widest">產品性質</label>
                    <select id="edit-prod-type" class="w-full border-b-2 p-2 font-black bg-slate-50">
                        <option value="成品">成品</option><option value="原料">原料</option>
                    </select>
                </div>
                <div class="col-span-2">
                    <label class="block text-xs font-bold text-slate-400 mb-1 uppercase">品名</label>
                    <input type="text" id="edit-name" required class="w-full border-b-4 border-slate-100 p-2 text-xl font-black">
                </div>
                <div>
                    <label class="block text-xs font-bold text-slate-400 mb-1">茶種</label>
                    <select id="edit-category" class="w-full border-b-2 p-2 font-bold"><option>烏龍茶</option><option>普洱茶</option><option>紅茶</option><option>綠茶</option><option>白茶</option><option>其他</option></select>
                </div>
                <div>
                    <label class="block text-xs font-bold text-indigo-500 mb-1">建議售價</label>
                    <input type="number" id="edit-price" required class="w-full border-b-4 border-indigo-100 p-2 font-black text-indigo-600">
                </div>
                <div>
                    <label class="block text-xs font-bold text-red-400 mb-1 uppercase">安全庫存</label>
                    <input type="number" id="edit-safe-stock" required class="w-full border-b-2 p-2">
                </div>
                <div class="col-span-2 flex justify-end gap-3 mt-8">
                    <button type="button" onclick="closeModal('edit-product-modal')" class="text-slate-400 font-bold">取消</button>
                    <button type="submit" class="bg-indigo-600 text-white px-10 py-3 rounded-2xl font-black shadow-lg">儲存更動</button>
                </div>
            </form>
        </div>
    </div>

    <!-- 往來對象 Modal -->
    <div id="entity-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50">
        <div class="bg-white rounded-[2.5rem] p-10 w-full max-w-4xl shadow-2xl flex flex-col max-h-[85vh]">
            <div class="flex justify-between items-center mb-6 border-b pb-4">
                <h2 class="text-2xl font-black text-indigo-900">👥 對象管理</h2>
                <button onclick="closeModal('entity-modal')" class="text-slate-400 text-4xl">&times;</button>
            </div>
            <div class="grid grid-cols-1 lg:grid-cols-3 gap-8 overflow-hidden">
                <div class="bg-slate-50 p-6 rounded-3xl border border-slate-100">
                    <h3 class="font-bold mb-4">新增對象</h3>
                    <form onsubmit="handleEntityAdd(event)" class="space-y-4 text-sm">
                        <select id="ent-type" class="w-full border p-3 rounded-xl font-bold bg-white">
                            <option value="SUPPLIER">🌿 供應商</option><option value="CUSTOMER">🛒 客戶</option>
                        </select>
                        <input type="text" id="ent-name" required placeholder="名稱" class="w-full border p-3 rounded-xl shadow-inner">
                        <input type="text" id="ent-contact" placeholder="聯絡人" class="w-full border p-3 rounded-xl shadow-inner">
                        <input type="text" id="ent-phone" placeholder="電話" class="w-full border p-3 rounded-xl shadow-inner">
                        <button type="submit" class="w-full bg-indigo-600 text-white py-3 rounded-xl font-bold shadow-lg">建立</button>
                    </form>
                </div>
                <div class="lg:col-span-2 overflow-y-auto custom-scrollbar">
                    <table class="w-full text-left text-sm">
                        <thead class="sticky top-0 bg-white border-b"><tr class="text-slate-400 font-bold"><th class="py-3">類型</th><th>名稱</th><th>聯絡人</th><th>電話</th></tr></thead>
                        <tbody id="entity-table-body"></tbody>
                    </table>
                </div>
            </div>
        </div>
    </div>

    <!-- 新增茶品 Modal -->
    <div id="add-product-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 backdrop-blur-sm">
        <div class="bg-white rounded-[2.5rem] p-10 w-full max-w-lg shadow-2xl overflow-y-auto max-h-[90vh]">
            <h2 class="text-3xl font-black mb-6 text-green-900 border-b-4 border-green-50 pb-3">建立新茶品</h2>
            <form id="add-product-form" onsubmit="handleAddProduct(event)" class="grid grid-cols-2 gap-4">
                <div class="col-span-2">
                    <label class="text-xs font-bold text-slate-400">產品性質</label>
                    <select id="new-prod-type" class="w-full border-b-2 p-2 font-bold focus:border-green-600 outline-none"><option value="成品">📦 分裝成品</option><option value="原料">🌿 原料散茶</option></select>
                </div>
                <div class="col-span-2"><label class="text-xs font-bold text-slate-400">品名</label><input type="text" id="new-name" required class="w-full border-b-2 p-2 text-xl font-black focus:border-green-600 outline-none"></div>
                <div><label class="text-xs font-bold text-slate-400">SKU</label><input type="text" id="new-sku" required class="w-full border-b-2 p-2 font-mono outline-none focus:border-green-600"></div>
                <div><label class="text-xs font-bold text-slate-400">茶種</label><select id="new-category" class="w-full border-b-2 p-2 font-bold focus:border-green-600 outline-none"><option>烏龍茶</option><option>普洱茶</option><option>紅茶</option><option>綠茶</option><option>白茶</option><option>其他</option></select></div>
                <div><label class="text-xs font-bold text-slate-400">產地</label><select id="new-origin" class="w-full border-b-2 p-2 font-bold focus:border-green-600 outline-none"><option>阿里山</option><option>杉林溪</option><option>梨山</option><option>鹿谷</option><option>雲南</option><option>福建</option><option>其他</option></select></div>
                <div><label class="text-xs font-bold text-green-600 font-bold">單位</label><select id="new-unit" class="w-full border-b-2 p-2 font-bold focus:border-green-600 outline-none"><option value="餅">餅</option><option value="磚">磚</option><option value="包">包</option><option value="kg">kg</option><option value="g">g</option></select></div>
                <div><label class="text-xs font-bold text-indigo-500">建議售價</label><input type="number" id="new-price" value="0" class="w-full border-b-2 p-2 font-bold outline-none focus:border-indigo-500"></div>
                <div class="col-span-2 flex justify-end mt-6"><button type="button" onclick="closeModal('add-product-modal')" class="px-6 text-slate-400 font-bold">取消</button><button type="submit" class="bg-green-600 text-white px-12 py-3 rounded-2xl font-black shadow-xl">存檔</button></div>
            </form>
        </div>
    </div>

    <!-- 進出庫作業 Modal -->
    <div id="stock-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 backdrop-blur-sm">
        <div class="bg-white rounded-3xl p-8 w-full max-w-md shadow-2xl">
            <h2 id="modal-title" class="text-2xl font-black mb-6 text-slate-800 border-b-4 border-slate-100 pb-3">庫存作業</h2>
            <form onsubmit="handleStockChange(event)">
                <input type="hidden" id="modal-product-id">
                <div class="mb-4"><label class="block text-xs font-bold text-slate-400 mb-1 uppercase">交易類型</label><select id="modal-type" class="w-full border-2 p-4 rounded-xl font-black bg-slate-50" onchange="toggleEntitySelect()"><option value="IN">進貨入庫 (+)</option><option value="OUT">銷貨出庫 (-)</option><option value="ADJ">調整 / 校準</option></select></div>
                <div class="mb-4" id="entity-select-area"><label class="block text-xs font-bold text-indigo-400 mb-1">往來對象</label><select id="modal-entity-id" class="w-full border-2 p-4 rounded-xl font-bold bg-white outline-none focus:border-indigo-500"></select></div>
                <div class="mb-4"><label class="block text-xs font-bold text-slate-400 mb-1">數量</label><div class="flex items-center"><input type="number" id="modal-qty" step="0.01" required class="flex-1 border-2 p-4 rounded-xl text-2xl font-black shadow-inner outline-none focus:border-green-500"><span id="modal-qty-unit" class="ml-4 font-black text-green-700 text-xl w-12 text-center font-mono">單</span></div></div>
                <div id="price-field" class="mb-4"><label class="block text-xs font-bold text-slate-400 mb-1 uppercase">紀錄單價</label><input type="number" id="modal-price" step="0.01" value="0" class="w-full border-2 p-4 rounded-xl text-xl font-mono shadow-inner outline-none focus:border-green-500"></div>
                <div class="mb-6"><label class="block text-xs font-bold text-slate-400 mb-1">備註</label><input type="text" id="modal-reason" class="w-full border-2 p-4 rounded-xl shadow-inner outline-none focus:border-green-500"></div>
                <div class="flex justify-end gap-3"><button type="button" onclick="closeModal('stock-modal')" class="text-slate-400 font-bold">取消</button><button type="submit" class="bg-green-600 text-white px-10 py-4 rounded-xl font-black shadow-xl transition-all">確認提交</button></div>
            </form>
        </div>
    </div>

    <!-- 歷史紀錄 Modal -->
    <div id="log-modal" class="hidden fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50">
        <div class="bg-white rounded-[2rem] shadow-2xl w-full max-w-5xl max-h-[85vh] overflow-hidden flex flex-col">
            <div class="p-6 border-b flex justify-between items-center bg-slate-50"><h2 id="log-modal-title" class="text-2xl font-black text-slate-800 tracking-tighter">異動紀錄</h2><button onclick="closeModal('log-modal')" class="text-slate-400 text-4xl">&times;</button></div>
            <div class="p-6 overflow-y-auto flex-1 custom-scrollbar"><table class="w-full text-left text-xs font-bold text-slate-600"><thead><tr class="border-b-2 border-slate-100 text-slate-400 uppercase tracking-widest"><th class="py-4 px-2">發生時間</th><th>類型</th><th>往來對象</th><th class="text-right">變動量</th><th class="text-right">餘額</th><th class="text-right">單價參考</th><th>備註原因</th></tr></thead><tbody id="log-table-body"></tbody></table></div>
        </div>
    </div>

    <script>
        let allProducts = [];
        let allEntities = [];
        let distChart = null;

        // 匯出功能 (補回前端邏輯)
        function exportInventory() {
            window.location.href = '/api/export/inventory';
        }
        
        async function fetchStats() {
            const res = await fetch('/api/stats');
            const data = await res.json();
            document.getElementById('stat-total-value').innerText = `$${data.total_value.toLocaleString()}`;
            document.getElementById('stat-total-items').innerText = data.total_items;
            document.getElementById('stat-low-stock').innerText = data.low_stock_count;
            updateCharts(data);
        }

        function updateCharts(data) {
            const ctx = document.getElementById('distributionChart').getContext('2d');
            if (distChart) distChart.destroy();
            distChart = new Chart(ctx, {
                type: 'doughnut',
                data: {
                    labels: data.distribution.map(d => d.name),
                    datasets: [{
                        data: data.distribution.map(d => d.value),
                        backgroundColor: ['#10b981', '#6366f1', '#f59e0b', '#ef4444', '#8b5cf6', '#ec4899']
                    }]
                },
                options: { plugins: { legend: { position: 'bottom' } } }
            });

            const sortedByProfit = [...allProducts]
                .filter(p => p.prod_type === '成品')
                .map(p => ({...p, margin: p.price - p.avg_cost}))
                .sort((a,b) => b.margin - a.margin).slice(0, 5);
            
            document.getElementById('profit-list').innerHTML = sortedByProfit.map(p => `
                <div class="bg-white p-4 rounded-2xl shadow-sm border border-slate-100 flex justify-between items-center hover:shadow-md transition-all">
                    <div><p class="text-[10px] font-black text-slate-300">#${p.sku}</p><p class="font-black text-slate-800">${p.name}</p></div>
                    <div class="text-right"><p class="text-[10px] font-bold text-green-500 uppercase">毛利參考</p><p class="text-lg font-black text-green-700">$${p.margin.toFixed(1)}</p></div>
                </div>`).join('') || '<p class="text-center text-slate-400">尚無分析數據</p>';
        }

        async function fetchEntities() {
            const res = await fetch('/api/entities');
            allEntities = await res.json();
            document.getElementById('entity-table-body').innerHTML = allEntities.map(e => `
                <tr class="border-b border-slate-50 hover:bg-slate-50 transition"><td class="py-3 px-1"><span class="${e.type === 'SUPPLIER' ? 'bg-orange-100 text-orange-600' : 'bg-blue-100 text-blue-600'} px-2 py-0.5 rounded-lg text-[10px] font-black">${e.type === 'SUPPLIER' ? '供應商' : '客戶'}</span></td><td class="font-bold text-slate-700">${e.name}</td><td class="text-slate-500">${e.contact_person || '-'}</td><td class="font-mono text-slate-500">${e.phone || '-'}</td></tr>`).join('');
        }

        async function fetchProducts() {
            const res = await fetch('/api/products');
            allProducts = await res.json();
            renderProducts(allProducts);
            fetchStats();
        }

        function renderProducts(products) {
            const container = document.getElementById('product-list');
            if (products.length === 0) {
                container.innerHTML = `<div class="col-span-full text-center py-20 text-slate-300 font-black"><p class="text-6xl mb-4 opacity-20">🍵</p><p>目前無資料</p></div>`;
                return;
            }
            container.innerHTML = products.map(p => {
                const isLowStock = p.current_stock <= p.safe_stock;
                const typeColor = p.prod_type === '原料' ? 'bg-orange-50 text-orange-600 border-orange-200' : 'bg-blue-50 text-blue-600 border-blue-200';
                return `
                <div class="bg-white rounded-[2.5rem] shadow-xl hover:shadow-2xl transition-all duration-500 p-8 border-t-[12px] ${isLowStock ? 'border-red-500' : 'border-green-600'} group relative flex flex-col justify-between overflow-hidden">
                    <div>
                        <div class="flex justify-between items-start mb-6">
                            <div class="flex-1">
                                <div class="flex items-center gap-2 mb-3"><span class="bg-slate-100 text-slate-400 px-3 py-1 rounded-xl text-[10px] font-mono font-black border border-slate-200">#${p.sku}</span><span class="${typeColor} px-3 py-1 rounded-xl text-[10px] font-black border uppercase italic">${p.prod_type}</span></div>
                                <h3 class="text-2xl font-black text-slate-900 leading-tight pr-12 group-hover:text-green-800 transition">${p.name}</h3>
                                <p class="text-xs text-slate-400 mt-2 font-black tracking-wider opacity-60">${p.origin} · ${p.vintage}年採 · ${p.category}</p>
                            </div>
                            <div class="absolute top-6 right-6 flex flex-col gap-2 z-20">
                                <button onclick="openEditModal(${p.id})" class="p-3 bg-white text-slate-400 rounded-2xl hover:bg-indigo-600 hover:text-white transition shadow-sm border border-slate-100"><svg class="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M11 5H6a2 2 0 00-2 2v11a2 2 0 002 2h11a2 2 0 002-2v-5m-1.414-9.414a2 2 0 112.828 2.828L11.828 15H9v-2.828l8.586-8.586z"></path></svg></button>
                            </div>
                        </div>
                        <div class="grid grid-cols-2 gap-4 bg-slate-50 p-6 rounded-[2rem] border border-slate-100 shadow-inner mb-4">
                            <div><p class="text-[9px] text-slate-400 font-black mb-1 uppercase tracking-widest">現有庫存</p><p class="text-3xl font-black ${isLowStock ? 'text-red-600' : 'text-slate-800'}">${p.current_stock.toLocaleString()}<span class="text-xs font-normal ml-1 opacity-40">${p.base_unit}</span></p></div>
                            <div class="text-right border-l pl-5 border-slate-200"><p class="text-[9px] text-slate-400 font-black mb-1 uppercase tracking-widest">平均成本</p><p class="text-xl font-mono font-black text-indigo-700">$${p.avg_cost.toFixed(1)}</p></div>
                        </div>
                        <div class="flex justify-between items-center px-4 mb-6">
                            <div class="text-left"><p class="text-[9px] text-slate-400 font-black uppercase">建議售價</p><p class="font-black text-indigo-900">$${p.price.toLocaleString()}</p></div>
                            <div class="text-right"><p class="text-[9px] text-slate-400 font-black uppercase">預估獲利</p><p class="font-black text-green-600">$${(p.price - p.avg_cost).toFixed(1)}</p></div>
                        </div>
                    </div>
                    <div class="flex gap-3">
                        <button onclick="openStockModal(${p.id}, '${p.name}', 'IN', '${p.base_unit}')" class="flex-1 bg-green-600 text-white py-4 rounded-2xl hover:bg-green-700 font-black shadow-lg transition-all active:scale-95 text-sm">進貨</button>
                        <button onclick="openStockModal(${p.id}, '${p.name}', 'OUT', '${p.base_unit}')" class="flex-1 bg-white border-2 border-red-50 text-red-500 py-4 rounded-2xl hover:bg-red-50 font-black active:scale-95 text-sm transition-all">銷貨</button>
                        <button onclick="openStockModal(${p.id}, '${p.name}', 'ADJ', '${p.base_unit}')" class="px-5 bg-slate-800 text-white rounded-2xl hover:bg-black font-black active:scale-95 transition-all">盤</button>
                    </div>
                    <button onclick="viewLogs(${p.id}, '${p.name}')" class="mt-6 pt-4 border-t border-dashed border-slate-100 text-[10px] font-black text-slate-400 hover:text-green-600 transition tracking-widest uppercase italic text-left">🔍 檢視完整日誌</button>
                </div>`}).join('');
        }

        function showModal(id) { 
            document.getElementById(id).classList.remove('hidden'); 
            if(id === 'entity-modal') fetchEntities();
            if(id === 'report-modal') fetchStats();
        }
        function closeModal(id) { document.getElementById(id).classList.add('hidden'); }

        async function handleEntityAdd(e) {
            e.preventDefault();
            const data = { type: document.getElementById('ent-type').value, name: document.getElementById('ent-name').value, contact_person: document.getElementById('ent-contact').value, phone: document.getElementById('ent-phone').value };
            const res = await fetch('/api/entities', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data) });
            if(res.ok) { fetchEntities(); e.target.reset(); }
        }

        function toggleEntitySelect() {
            const type = document.getElementById('modal-type').value;
            const area = document.getElementById('entity-select-area');
            const select = document.getElementById('modal-entity-id');
            if(type === 'ADJ') { area.classList.add('hidden'); return; }
            area.classList.remove('hidden');
            const targetType = type === 'IN' ? 'SUPPLIER' : 'CUSTOMER';
            const filtered = allEntities.filter(e => e.type === targetType);
            select.innerHTML = filtered.map(e => `<option value="${e.id}">${e.name}</option>`).join('') || '<option value="">請先建立對象...</option>';
        }

        function openStockModal(id, name, type, unit) {
            document.getElementById('modal-product-id').value = id;
            document.getElementById('modal-title').innerText = name + (type === 'IN' ? ' - 入庫' : (type === 'OUT' ? ' - 出庫' : ' - 校準'));
            document.getElementById('modal-type').value = type;
            document.getElementById('modal-qty-unit').innerText = unit;
            document.getElementById('price-field').className = (type === 'ADJ') ? 'hidden' : 'mb-4';
            toggleEntitySelect();
            showModal('stock-modal');
        }

        async function handleStockChange(e) {
            e.preventDefault();
            const data = { product_id: parseInt(document.getElementById('modal-product-id').value), entity_id: parseInt(document.getElementById('modal-entity-id').value) || null, type: document.getElementById('modal-type').value, qty: parseFloat(document.getElementById('modal-qty').value), unit_price: parseFloat(document.getElementById('modal-price').value || 0), reason: document.getElementById('modal-reason').value };
            const res = await fetch('/api/inventory/change', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data) });
            if(res.ok) { fetchProducts(); closeModal('stock-modal'); }
        }

        function openEditModal(id) {
            const p = allProducts.find(item => item.id === id);
            if (!p) return;
            document.getElementById('edit-id').value = p.id;
            document.getElementById('edit-name').value = p.name;
            document.getElementById('edit-prod-type').value = p.prod_type;
            document.getElementById('edit-category').value = p.category;
            document.getElementById('edit-vintage').value = p.vintage;
            document.getElementById('edit-safe-stock').value = p.safe_stock;
            document.getElementById('edit-price').value = p.price;
            showModal('edit-product-modal');
        }

        async function handleEditProduct(e) {
            e.preventDefault();
            const id = document.getElementById('edit-id').value;
            const data = { 
                name: document.getElementById('edit-name').value, 
                category: document.getElementById('edit-category').value, 
                origin: allProducts.find(x => x.id == id).origin, 
                vintage: parseInt(document.getElementById('edit-vintage').value), 
                safe_stock: parseFloat(document.getElementById('edit-safe-stock').value), 
                prod_type: document.getElementById('edit-prod-type').value,
                price: parseFloat(document.getElementById('edit-price').value)
            };
            const res = await fetch(`/api/products/${id}`, { method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data) });
            if(res.ok) { fetchProducts(); closeModal('edit-product-modal'); }
        }

        async function handleAddProduct(e) {
            e.preventDefault();
            const data = { sku: document.getElementById('new-sku').value, name: document.getElementById('new-name').value, category: document.getElementById('new-category').value, origin: document.getElementById('new-origin').value, vintage: parseInt(document.getElementById('new-vintage').value || 2025), base_unit: document.getElementById('new-unit').value, price: parseFloat(document.getElementById('new-price').value || 0), location: '倉位1', safe_stock: 10, prod_type: document.getElementById('new-prod-type').value };
            const res = await fetch('/api/products', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data) });
            if(res.ok) { fetchProducts(); closeModal('add-product-modal'); e.target.reset(); }
        }

        async function viewLogs(id, name) {
            const res = await fetch(`/api/logs/${id}`);
            const logs = await res.json();
            document.getElementById('log-modal-title').innerText = `${name} - 異動明細`;
            const tbody = document.getElementById('log-table-body');
            tbody.innerHTML = logs.map(l => `
                <tr class="border-b border-slate-50 hover:bg-slate-50 transition">
                    <td class="py-4 px-2 font-mono text-slate-400 text-[10px]">${new Date(l.timestamp).toLocaleString()}</td>
                    <td class="py-4 text-indigo-500">${l.type}</td>
                    <td class="py-4 text-slate-800">${l.entity_name || '-'}</td>
                    <td class="py-4 text-right text-slate-800">${l.delta_qty > 0 ? '+' : ''}${l.delta_qty} ${l.base_unit}</td>
                    <td class="py-4 text-right text-slate-400">${l.after_qty} ${l.base_unit}</td>
                    <td class="py-4 text-right text-slate-900 font-mono font-bold">$${l.unit_price.toFixed(1)}</td>
                    <td class="py-4 text-slate-400 italic">${l.reason || '-'}</td>
                </tr>`).join('');
            showModal('log-modal');
        }

        function filterByType(type) {
            const btns = { 'all': 'filter-all', '原料': 'filter-raw', '成品': 'filter-prod' };
            Object.keys(btns).forEach(k => { document.getElementById(btns[k]).className = (k === type) ? "px-4 py-2 rounded-xl text-sm font-bold bg-green-600 text-white transition shadow-sm" : "px-4 py-2 rounded-xl text-sm font-bold text-slate-500 hover:bg-slate-50 transition"; });
            renderProducts(type === 'all' ? allProducts : allProducts.filter(p => p.prod_type === type));
        }

        window.onload = async () => { await fetchEntities(); await fetchProducts(); };
    </script>
</body>
</html>
    """

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)