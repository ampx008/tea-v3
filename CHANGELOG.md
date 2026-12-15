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

## 2026-12-12 — 修復已知未修項目

### 錯誤現象與根本原因

1. 作廢進貨單只還原庫存數量，`void_order` 未同步還原加權平均成本：
   進貨 100@50、100@70（平均成本 60）後作廢第二張，庫存回到 100，
   平均成本卻停留在 60，庫存總值因此高估。
2. 編輯銷貨單（`PUT /api/orders/{id}`）未檢查庫存：庫存 100、已銷 30
   的單據改成銷 150 仍可過帳，庫存變成 -50。

### 修正方式

1. `void_order` 作廢進貨單時，將該批成本自總成本扣除後重算平均成本：
   `new_avg = (現有庫存 × 現平均成本 − 作廢數量 × 該批單價) / 作廢後庫存`；
   作廢後庫存為 0 時平均成本歸 0。作廢後庫存為負（該批已部分售出）
   時維持原平均成本，是否應阻擋作廢待確認。
2. `update_existing_order` 編輯銷貨單時比照新增銷貨單檢查庫存，
   不足時回「庫存不足」並 rollback，原單據與庫存不變。

### 驗證

新增 2 個 pytest 測試，修復前 2 failed / 4 passed，修復後 6 passed：

- `test_void_purchase_restores_average_cost`：作廢 100@70 後庫存 100、平均成本還原為 50
- `test_edit_out_order_beyond_stock_blocked_and_rolled_back`：銷貨單 30 改 150 被擋下，原單據與庫存不變

## 2026-12-12 — 修復編輯進貨單未還原平均成本（2026-12-15 推送）

### 錯誤現象與根本原因

編輯進貨單（`PUT /api/orders/{id}`）沖銷舊單時只還原庫存數量，
未還原加權平均成本：進貨 100@50、100@70（平均成本 60）後把第二張
改為 100@90，平均成本算成 75，正確應為 (100×50 + 100×90) / 200 = 70。

### 修正方式

`update_existing_order` 沖銷舊進貨單時比照作廢進貨單，將該批成本自
總成本扣除後重算平均成本；沖銷後庫存為 0 時平均成本歸 0，沖銷後
庫存為負（該批已部分售出）時維持原平均成本，與作廢的現行行為一致。

### 驗證

新增 `test_edit_in_order_restores_average_cost`，修復前 1 failed / 6 passed
（平均成本 75 ≠ 70，bug 實測重現），修復後 7 passed。
