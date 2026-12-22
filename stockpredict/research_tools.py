"""Read-only tools the research assistant may call.

Every result becomes numbered evidence, so an answer cites a price or a forecast the same
way it cites a news passage. Arithmetic happens here, never in the language model.
"""

import logging
from decimal import Decimal

import psycopg

from stockpredict import gemini, scoreboard
from stockpredict.calendar import data_status, date_path
from stockpredict.data import DataSourceError
from stockpredict.forecast import analyze
from stockpredict.quotes import taiwan_quote
from stockpredict.research_data import COMPANIES
from stockpredict.research_search import search
from stockpredict.twse import twse_data

logger = logging.getLogger(__name__)
MAX_QUERY = 300
MAX_DAYS = 10
PRICE_PAGE = "https://www.twse.com.tw/zh/trading/historical/stock-day.html"
FORECAST_NOTICE = "forecast"
_SYMBOL = {
    "type": "string",
    "enum": list(COMPANIES),
    "description": "股票代碼：" + "、".join(f"{code} {name}" for code, name in COMPANIES.items()),
}
DECLARATIONS = [
    {
        "name": "search_documents",
        "description": (
            "搜尋新聞整理、公司重大訊息與法說會紀要（英文）的段落。"
            "問事件、原因、產品、展望或管理層說法時使用。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "完整的搜尋句，不要只給代碼。找法說會內容時中英文並列",
                },
                "symbol": {**_SYMBOL, "description": "只看單一公司時才填。產業消息不要填"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "income_statement",
        "description": "查一家公司最新一季的營收、毛利率、營業利益率、淨利與 EPS。",
        "parameters": {
            "type": "object",
            "properties": {"symbol": _SYMBOL},
            "required": ["symbol"],
        },
    },
    {
        "name": "closing_price",
        "description": "查一家公司最近一個交易日的證交所收盤價與漲跌。不是即時報價。",
        "parameters": {
            "type": "object",
            "properties": {"symbol": _SYMBOL},
            "required": ["symbol"],
        },
    },
    {
        "name": "price_forecast",
        "description": "取得本站 Ridge AR(5) 模型的收盤價預測，以及它和簡單基準比較的回測結果。",
        "parameters": {
            "type": "object",
            "properties": {
                "symbol": _SYMBOL,
                "days": {"type": "integer", "description": f"預測幾個交易日，1 到 {MAX_DAYS}"},
            },
            "required": ["symbol", "days"],
        },
    },
]


class ToolInputError(Exception):
    """The model sent arguments the tool does not accept."""


def _company(arguments):
    code = arguments.get("symbol")
    if code not in COMPANIES:
        raise ToolInputError("symbol")
    return code, COMPANIES[code]


def _evidence(kind, title, published_on, url, content, notice=None):
    return {
        "kind": kind,
        "title": title,
        "published_on": published_on,
        "url": url,
        "content": content,
        "notice": notice,
    }


def search_documents(arguments):
    query = arguments.get("query")
    if not isinstance(query, str) or not 1 <= len(query.strip()) <= MAX_QUERY:
        raise ToolInputError("query")
    symbol = f"{_company(arguments)[0]}.TW" if arguments.get("symbol") else None
    vector = failure = None
    try:
        vector = gemini.embed_query(query.strip())
    except gemini.GeminiError as exc:
        failure = exc
        logger.warning("Searching by keyword only: %s", exc.code)
    with scoreboard.connect() as connection:
        rows = search(connection, query, vector, symbol=symbol)
    if failure and not rows:
        # Keywords alone cannot show that the data is missing.
        raise failure
    return [
        _evidence(
            row["source_type"],
            row["title"],
            row["published_on"].isoformat(),
            row["url"],
            row["content"],
        )
        for row in rows
    ]


def _figures(values):
    """Format amounts stored in thousands of TWD, and derive the margins."""
    revenue = values["revenue"]

    def amount(name):
        return f"{values[name] / 100_000:,.2f} 億元"

    def margin(name):
        return f"{values[name] / revenue * 100:.2f}%" if revenue > 0 else "無法計算"

    return (
        f"營業收入 {amount('revenue')}、毛利率 {margin('gross_profit')}、"
        f"營業利益率 {margin('operating_income')}、"
        f"歸屬母公司淨利 {amount('net_income_parent')}、EPS {values['eps']:.2f} 元"
    )


def income_statement(arguments):
    code, name = _company(arguments)
    with scoreboard.connect() as connection:
        rows = connection.execute(
            """SELECT fiscal_year, quarter, year_to_date, reported_on, url
            FROM sp_income_statements WHERE symbol = %s
            ORDER BY fiscal_year DESC, quarter DESC LIMIT 2""",
            (f"{code}.TW",),
        ).fetchall()
    if not rows:
        return []
    latest = rows[0]
    year, quarter = latest["fiscal_year"], latest["quarter"]
    total = {key: Decimal(value) for key, value in latest["year_to_date"].items()}
    previous = next(
        (r for r in rows[1:] if (r["fiscal_year"], r["quarter"]) == (year, quarter - 1)), None
    )
    if quarter == 1:
        text = f"{year} 年第 1 季單季：{_figures(total)}。"
    else:
        text = f"{year} 年前 {quarter} 季累計（不是單季）：{_figures(total)}。"
        if previous:
            single = {k: v - Decimal(previous["year_to_date"][k]) for k, v in total.items()}
            text += f"第 {quarter} 季單季（累計相減）：{_figures(single)}。"
        else:
            text += f"第 {quarter} 季單季數字：資料庫缺少前一季，無法計算。"
    return [
        _evidence(
            "financials",
            f"{name} {year} 年第 {quarter} 季綜合損益表",
            latest["reported_on"].isoformat(),
            latest["url"],
            text,
        )
    ]


def closing_price(arguments):
    code, name = _company(arguments)
    quote = taiwan_quote(f"{code}.TW")
    text = f"{name}（{code}）{quote['session_date']} 收盤價 {quote['close']:,.2f} 元"
    if quote["day_change"] is not None:
        text += f"，較前一交易日 {quote['day_change']:+,.2f} 元（{quote['day_change_pct']:+.2f}%）"
    text += "。" if quote["fresh"] else "。最新交易日的收盤價尚未取得，這是較早的資料。"
    return [_evidence("price", f"{name} 證交所每日收盤價", quote["session_date"], PRICE_PAGE, text)]


def price_forecast(arguments):
    code, name = _company(arguments)
    days = arguments.get("days")
    # JSON numbers may arrive as 5.0.
    if isinstance(days, bool) or not isinstance(days, int | float) or days != int(days):
        raise ToolInputError("days")
    if not 1 <= days <= MAX_DAYS:
        raise ToolInputError("days")
    points, _ = twse_data(f"{code}.TW")
    if data_status(points, "XTAI")["status"] != "current":
        raise DataSourceError("Latest session is missing")
    result = analyze(points, int(days))
    test = result["backtest"]
    path = "；".join(
        f"{p['date']} 估 {p['close']:,.2f} 元（情境區間 {p['lower']:,.2f} 至 {p['upper']:,.2f}）"
        for p in date_path(result["forecast"], result["as_of"], "XTAI")
    )
    verdict = "優於" if test["model_beats_baseline"] else "沒有優於"
    text = (
        f"以 {result['as_of']} 收盤價 {result['summary']['last_close']:,.2f} 元為起點：{path}。"
        f"近 {test['observations']} 次一日回測，模型平均誤差 {test['mae']:.2f} 元，"
        f"「直接用前一日價格」的平均誤差 {test['baseline_mae']:.2f} 元，模型{verdict}這個基準。"
    )
    return [
        _evidence(
            "forecast",
            f"{name} Ridge AR(5) 模型預測",
            result["as_of"],
            None,
            text,
            FORECAST_NOTICE,
        )
    ]


TOOLS = {
    "search_documents": search_documents,
    "income_statement": income_statement,
    "closing_price": closing_price,
    "price_forecast": price_forecast,
}


class Evidence:
    """Runs tools and numbers what they return, once per distinct item."""

    def __init__(self):
        self.items = []
        self.failed = False

    def run(self, name, arguments):
        tool = TOOLS.get(name)
        if tool is None or not isinstance(arguments, dict):
            return {"error": "沒有這個工具，或參數格式錯誤"}
        try:
            found = tool(arguments)
        except ToolInputError as exc:
            return {"error": f"參數 {exc} 不正確"}
        except (DataSourceError, gemini.GeminiError, psycopg.Error):
            self.failed = True
            return {"error": "資料來源暫時無法使用"}
        results = []
        for item in found:
            if item not in self.items:
                self.items.append(item)
            results.append(
                {
                    "編號": self.items.index(item) + 1,
                    "日期": item["published_on"],
                    "標題": item["title"],
                    "內容": item["content"],
                }
            )
        return {"results": results}
