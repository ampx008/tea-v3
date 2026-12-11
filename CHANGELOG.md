# 更新紀錄

## 2026-12-11 — 修復單號撞號 bug

### 錯誤現象

同一秒內建立兩張同類型單據（例如連續快速新增進貨單，或送出按鈕連點兩下），
第二張會建立失敗，畫面顯示原始資料庫錯誤：

```
UNIQUE constraint failed: orders.id
```

### 根本原因

`app.py` 的 `create_order` 用「前綴 + 時間」產生單號，時間只精確到秒：

```python
order_no = f"{prefix}{datetime.now().strftime('%Y%m%d%H%M%S')}"
# 例：PO20261211224111
```

同一秒內的同類型單據會產生相同單號，違反 `orders.id` 的主鍵唯一性，
整筆交易被 rollback，使用者只看到看不懂的 SQLite 錯誤訊息。

### 修正方式

單號時間格式改為精確到微秒，只改一行：

```python
# 加上微秒，避免同一秒內建立同類型單據時單號撞號
order_no = f"{prefix}{datetime.now().strftime('%Y%m%d%H%M%S%f')}"
# 例：PO20261211224359097859
```

### 驗證

新增 `test_app.py`（pytest，共 4 個測試），修復前先確認失敗、修復後全數通過：

- `test_rapid_same_type_orders_do_not_collide`：連續快速建立 5 張進貨單，單號不重複
- `test_weighted_average_cost`：進貨 100@50 + 100@70，平均成本 = 60
- `test_oversell_blocked`：庫存不足時銷貨被擋下
- `test_void_restores_stock`：作廢銷貨單後庫存沖銷還原

執行方式：

```bash
pip install fastapi uvicorn pydantic pytest httpx
python -m pytest test_app.py -v
```

### 已知未修項目（本次實測觀察）

- 作廢進貨單只還原庫存數量，不還原加權平均成本。
- 編輯銷貨單（`PUT /api/orders/{id}`）未檢查庫存，改大數量可能使庫存變負數。
