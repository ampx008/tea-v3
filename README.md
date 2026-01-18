🍃 茶葉進銷存管理系統 (Inventory Analytics v2.0.1)

這是一款專為茶葉貿易與分裝業務設計的專業級進銷存系統，採用 Python (FastAPI) 與響應式 HTML 介面開發。

核心功能

雙倉管理：區分原料散茶倉與分裝成品倉。

會計核算：內建加權平均成本 (Weighted Average Cost) 計算邏輯。

加工轉換：支援從散茶分裝至成品的數量與成本轉移。

數據分析：視覺化資金分佈圖表與獲利潛力排行。

審計軌跡：每一筆異動皆有詳細紀錄，並連結往來對象（供應商/客戶）。

技術棧

後端: Python 3.8+, FastAPI, SQLite

前端: Tailwind CSS, Chart.js, Vanilla JS

部署: 支援區網 HTTPS 模式多人協作

快速啟動

建立虛擬環境：python -m venv venv

啟動環境：venv\Scripts\activate (Windows)

安裝套件：pip install fastapi uvicorn pydantic

執行程式：python app.py

開發者

職位：專業程式總監 / 茶葉專家 / 會計師