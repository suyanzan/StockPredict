"use strict";
(() => {
  const root = document.getElementById("research-assistant");
  if (!root) return;
  const i18n = window.StockPredictI18n;
  i18n.register({
    "zh-TW": {
      "research.nav": "研究助理",
      "research.title": "個股研究助理",
      "research.copy": "詢問聯電、台積電、台達電的消息、財報、收盤價或模型預測。每句回答都附出處，不提供買賣建議。",
      "research.label": "輸入問題",
      "research.placeholder": "例如：台積電最新一季毛利率多少？",
      "research.submit": "送出問題",
      "research.privacy": "問題會送到 Google Gemini 免費服務，可能被用來改善其產品，請勿輸入個人或機密資料。每題獨立回答，不會記得上一題。",
      "research.limit": "每個瀏覽器每天可問 {count} 題。",
      "research.remaining": "今天還可以問 {count} 題。",
      "research.loading": "查資料中，通常需要數秒到一分鐘…",
      "research.example1": "最近有哪些跟台積電有關的消息？",
      "research.example2": "台達電最新一季的毛利率和 EPS 是多少？",
      "research.example3": "聯電昨天收盤多少？模型怎麼看接下來五天？",
      "research.no_answer": "目前收集的公開資料無法回答這個問題。買賣建議也不在回答範圍內。",
      "research.unavailable": "資料來源暫時無法使用，這題沒有查到足夠資料，請稍後再試。",
      "research.incomplete": "部分資料來源暫時無法使用，這個回答可能不完整。",
      "research.forecast": "模型預測只供研究參考，不是投資建議，也不保證未來表現。",
      "research.open": "開啟來源",
      "research.date": "資料日期 {date}",
      "research.kind.news": "新聞整理",
      "research.kind.announcement": "重大訊息",
      "research.kind.filing": "公司文件",
      "research.kind.financials": "財報",
      "research.kind.price": "收盤價",
      "research.kind.forecast": "模型預測",
      "research.error.visitor_limit": "你今天的題數已用完，台北時間午夜後可以再問。",
      "research.error.site_limit": "全站今天的題數已用完，台北時間午夜後可以再問。",
      "research.error.busy": "目前提問的人較多，請一分鐘後再試。",
      "research.error.other": "研究助理暫時無法使用，請稍後再試。",
    },
    en: {
      "research.nav": "Assistant",
      "research.title": "Stock research assistant",
      "research.copy": "Ask about news, financials, closing prices or model forecasts for UMC, TSMC and Delta Electronics. Every statement cites a source. No trading advice.",
      "research.label": "Your question",
      "research.placeholder": "For example: What was TSMC's latest gross margin?",
      "research.submit": "Ask",
      "research.privacy": "Questions go to the free Google Gemini service and may be used to improve its products. Do not enter personal or confidential information. Each question stands alone.",
      "research.limit": "Each browser can ask {count} questions a day.",
      "research.remaining": "{count} questions left today.",
      "research.loading": "Looking up data. This takes from a few seconds to a minute…",
      "research.example1": "What is the recent news about TSMC?",
      "research.example2": "What were Delta Electronics' latest gross margin and EPS?",
      "research.example3": "What was UMC's last close, and what does the model expect for five days?",
      "research.no_answer": "The public data collected so far cannot answer this. Trading advice is also out of scope.",
      "research.unavailable": "A data source is temporarily unavailable, so there was not enough data. Please try again later.",
      "research.incomplete": "A data source was temporarily unavailable, so this answer may be incomplete.",
      "research.forecast": "Model forecasts are for research only. They are not investment advice or a guarantee.",
      "research.open": "Open source",
      "research.date": "Data date {date}",
      "research.kind.news": "News brief",
      "research.kind.announcement": "Announcement",
      "research.kind.filing": "Company filing",
      "research.kind.financials": "Financials",
      "research.kind.price": "Closing price",
      "research.kind.forecast": "Model forecast",
      "research.error.visitor_limit": "You have used today's questions. Try again after midnight Taipei time.",
      "research.error.site_limit": "The site has used today's questions. Try again after midnight Taipei time.",
      "research.error.busy": "The assistant is busy. Please try again in a minute.",
      "research.error.other": "The assistant is temporarily unavailable. Please try again later.",
    },
  });
  const t = (key, values) => i18n.t(`research.${key}`, values);
  const node = (tag, cls, text) => {
    const element = document.createElement(tag);
    if (cls) element.className = cls;
    if (text != null) element.textContent = text;
    return element;
  };
  const input = document.getElementById("research-question");
  const submit = document.getElementById("research-submit");
  const status = document.getElementById("research-status");
  const log = document.getElementById("research-log");
  const errors = ["visitor_limit", "site_limit", "busy"];
  const entries = [];
  let state = null;
  let sequence = 0;

  function safeLink(url) {
    try {
      const parsed = new URL(url);
      return parsed.protocol === "https:" && !parsed.username && !parsed.password ? parsed.href : null;
    } catch {
      return null;
    }
  }

  function renderSource(entry, source) {
    const box = node("details");
    box.id = `research-${entry.id}-${source.number}`;
    box.append(node("summary", "", `[${source.number}] ${t(`kind.${source.kind}`)} · ${source.title} · ${t("date", { date: source.published_on })}`));
    box.append(node("p", "", source.passage));
    const href = source.url && safeLink(source.url);
    if (href) {
      const link = node("a", "", t("open"));
      link.href = href;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      box.append(link);
    }
    return box;
  }

  function renderEntry(entry) {
    const card = node("article", "research-entry");
    card.append(node("h3", "", entry.question));
    const { result } = entry;
    if (result.status !== "answered") {
      card.append(node("p", "", t(result.status === "unavailable" ? "unavailable" : "no_answer")));
      return card;
    }
    for (const statement of result.statements) {
      const line = node("p", "", statement.text);
      for (const number of statement.sources) {
        const mark = node("sup");
        const link = node("a", "", `[${number}]`);
        link.href = `#research-${entry.id}-${number}`;
        link.addEventListener("click", () => {
          document.getElementById(`research-${entry.id}-${number}`).open = true;
        });
        mark.append(link);
        line.append(mark);
      }
      card.append(line);
    }
    if (result.notices.includes("forecast")) card.append(node("p", "research-notice", t("forecast")));
    if (result.incomplete) card.append(node("p", "research-notice", t("incomplete")));
    result.sources.forEach((source) => card.append(renderSource(entry, source)));
    return card;
  }

  function render() {
    status.textContent = state ? t(state.key, state.values) : "";
    log.replaceChildren(...entries.map(renderEntry));
    const examples = [1, 2, 3].map((number) => {
      const button = node("button", "", t(`example${number}`));
      button.type = "button";
      button.addEventListener("click", () => {
        input.value = button.textContent;
        input.focus();
      });
      return button;
    });
    document.getElementById("research-examples").replaceChildren(...examples);
  }

  async function ask(event) {
    event.preventDefault();
    const question = input.value.trim();
    if (!question || submit.disabled) return;
    submit.disabled = true;
    state = { key: "loading" };
    render();
    const request = new AbortController();
    const timer = setTimeout(() => request.abort(), 120000);
    try {
      const response = await fetch("/api/research/questions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ question }),
        signal: request.signal,
      });
      const result = await response.json();
      if (response.ok) {
        entries.unshift({ id: ++sequence, question, result });
        input.value = "";
        state = { key: "remaining", values: { count: result.remaining } };
      } else {
        state = { key: `error.${errors.includes(result.reason) ? result.reason : "other"}` };
      }
    } catch {
      state = { key: "error.other" };
    } finally {
      clearTimeout(timer);
      submit.disabled = false;
      render();
    }
  }

  async function start() {
    try {
      const response = await fetch("/api/research/status", { cache: "no-store" });
      const service = await response.json();
      if (!response.ok || service.enabled !== true) return;
      input.maxLength = service.max_question;
      state = { key: "limit", values: { count: service.daily_limit } };
      root.hidden = false;
      document.getElementById("research-nav").hidden = false;
      render();
    } catch {
      // Without a working status the section stays hidden and the rest of the page is unaffected.
    }
  }

  document.getElementById("research-form").addEventListener("submit", ask);
  i18n.subscribe(render);
  start();
})();
