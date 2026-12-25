# 個股研究助理：資料整理

研究助理（開發中）的資料來源。收集後會用 Gemini 建立搜尋向量（見 [RESEARCH_RAG.md](RESEARCH_RAG.md)），不影響預測、成績或網頁。

| 資料 | 來源 | 存放位置 |
| --- | --- | --- |
| 重大訊息 | 證交所 OpenAPI `t187ap04_L`，只含前一天 | `sp_research_documents`、`sp_research_passages` |
| 每日消息 | 本專案 `data/daily-news/latest.json` 的 Git 歷史 | 同上 |
| 台達電法說會英文紀要 | 台達電投資人網頁的 PDF，最多四季 | 同上 |
| 綜合損益表 | 公開資訊觀測站 `t187ap06_L_ci.csv`，只含最新一季 | `sp_income_statements` |

只涵蓋聯電、台積電、台達電。每日消息全部保留，標題或摘要提到這三家公司，或觀察名單有連結時才標記股票。

## 規則

- **財報數字不切成段落。** 向量搜尋找的是語意相近的文字，不保證是正確的那一季，所以數字只從資料表查。
- **損益表是年初至今的累計值**，金額單位為新台幣千元，EPS 為元。單季數字要減去同年度前一季的累計值；缺少前一季時不能當成單季。
- 重大訊息沒有單則連結，出處指向公開資訊觀測站首頁。
- 內容沒變就不重寫；來源更正時，取代同一份文件的段落。
- **法說會 PDF 會還原缺字。** 這些檔案把 `ti`、`tt` 等連寫字母存成錯誤字元，程式依固定規則還原字母，不更動數字。段落上限是 1,200 字元，因為英文需要較長的篇幅才講得完一件事。
- 每個來源各自保存。任何一個失敗時，其他仍會存入，但工作會顯示失敗。
- **台達電紀要是例外。** 網站連不上、但資料庫已有紀要時，只記為 `warning`，工作不算失敗；連續 7 天都連不上才失敗。`sp_research_outages` 記錄開始連不上的時間，恢復後自動清除。網頁或 PDF 格式改變仍會立刻失敗。
- 下載遇到 429、5xx 或連線中斷時，隔 5、15、30 秒重試，最多 3 次；其他 4xx（例如 403）不重試。最後仍失敗時，log 會記下 `http_status`。

## 執行

GitHub Actions 的 **Collect research assistant data** 每天台北 09:40、13:40、21:40 執行，沿用 `SCOREBOARD_DATABASE_URL`。第一次執行會在該資料庫新增上述三張資料表和 `sp_research_outages`，不更動既有資料表。建立向量需要 `GEMINI_API_KEY`；缺少金鑰或額度用完時，資料仍會存入，下次執行再補向量。

本機執行時，先把要匯入的每日消息 JSON 放進同一個資料夾：

```bash
SCOREBOARD_DATABASE_URL=postgresql://... \
uv run --no-sync python -m stockpredict.research_data --news-dir /path/to/briefs
```
