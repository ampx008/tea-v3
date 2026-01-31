🍃 茶葉進銷存管理系統 (Master Pro v2.3)

這是一款專為茶葉貿易與分裝業務設計的專業級進銷存系統，支援多品項單據、貨架管理與 n8n 自動化。

核心功能

單據系統 (OMS)：支援多品項進/銷貨單、單據編輯與作廢沖銷。

貨架管理：精確紀錄茶品於 A-Z 排、01-10 格的位址，並整合至列印單據。

PDF 單據列印：支援瀏覽器原生列印為 PDF 格式，包含完整品項與位址。

n8n 自動化：內建 Webhook 觸發機制，可連動 Line 通知或 Google Sheets。

會計核算：加權平均成本計算、CSV 報表匯出、圖型化資產分析。

技術棧

後端: Python 3.8+, FastAPI, SQLite

前端: Tailwind CSS, Chart.js

依賴套件: fastapi, uvicorn, requests, pydantic

快速啟動

建立虛擬環境：python -m venv venv

啟動環境：venv\Scripts\activate (Windows)

安裝套件：

pip install fastapi uvicorn requests pydantic


執行程式：python app.py

自動化設定 (n8n)

在系統導航列點擊「⚙️ 系統設定」，貼入您的 n8n Webhook URL 即可啟用自動化通知功能。