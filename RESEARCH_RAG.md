# 個股研究助理：RAG

先找出和問題相關的段落，再讓 Gemini 只根據查到的內容回答。模型何時搜尋、怎麼搭配其他工具，見 [RESEARCH_AGENT.md](RESEARCH_AGENT.md)。

## 流程

1. **建立索引**（`research_search.index_passages`）：每日資料收集後，把新的或改過的段落轉成 768 維向量，存進 pgvector。沒變的段落不重算。
2. **搜尋**（`research_search.search`）：向量和關鍵字各取前 20 段，再合併取前 6 段。
3. **回答**（`research_answer.answer`）：模型回傳每句話和支持它的編號。
4. **檢查出處**（`cited_statements`）：程式刪掉不存在的編號，再刪掉沒有出處的句子。一句都不剩就回覆查無資料。

## 為什麼這樣做

- **混合搜尋：** 向量找得到換句話說的內容，但不擅長股票代碼和 CoWoS 這類專有名詞，關鍵字剛好補上。
- **向量服務故障或額度用完時只用關鍵字：** 結果可能較差，但仍附來源。連關鍵字都找不到時，回報資料來源無法使用，不說成查無資料。
- **用名次合併（RRF）：** 兩種搜尋的分數單位不同，不能直接相加，所以每段的分數是 `1 / (60 + 名次)` 的總和。
- **中文切成兩字一組：** 「台積電」變成「台積」「積電」，不需要另外裝斷詞字典。越少見的詞分數越高。
- **沒有向量索引：** 目前只有幾百段，逐一比較就夠快，而且結果精確。
- **程式檢查的限制：** 只能保證引用的段落真的存在，不能保證段落支持那句話。後者要靠 [30 題標準題](RESEARCH_EVAL.md) 評估。

## 模型與金鑰

- 回答用 `gemini-3.5-flash-lite`，可用 `GEMINI_CHAT_MODEL` 更換。向量用 `gemini-embedding-2`；更換後會自動重建全部向量。
- 金鑰放在 GitHub Secret `GEMINI_API_KEY`，不寫進網址、紀錄或錯誤訊息。
- 免費層的內容會被 Google 用來改善產品，所以只送公開資料和問題本身。

## 驗證

`tests/test_research_rag.py` 用假的 Gemini 回應和真實 PostgreSQL，不花額度。真實 Gemini 的評估見 [RESEARCH_EVAL.md](RESEARCH_EVAL.md)。

本機的 PostgreSQL 需要安裝 pgvector。
