import streamlit as st
import yfinance as yf
import plotly.graph_objects as go
import plotly.express as px
from plotly.subplots import make_subplots
import pandas as pd
import requests
import os
import io
import json
import time
from datetime import datetime, timedelta, timezone
from streamlit_searchbox import st_searchbox

# Horizontal legend anchored below every chart's plotting area.
BOTTOM_LEGEND = dict(orientation="h", yanchor="top", y=-0.2, xanchor="center", x=0.5, title_text="")


def render_chart(fig):
    """Place the legend at the bottom and render full-width."""
    fig.update_layout(legend=BOTTOM_LEGEND)
    st.plotly_chart(fig, use_container_width=True)


# Rolling-average window (trading days) for smoothing the P/E line, scaled to the
# selected time range so short views aren't over-smoothed and long views aren't
# left jagged.
PE_SMOOTH_WINDOWS = {"1M": 3, "3M": 5, "6M": 10, "1Y": 20, "2Y": 30, "5Y": 60, "10Y": 90}


def pe_smooth_window(time_range):
    return PE_SMOOTH_WINDOWS.get(time_range, 30)


def growth_labels(values):
    """Period-over-period growth labels (first blank), handling sign changes
    and negatives so a loss shrinking reads as positive."""
    labels = [""]
    for i in range(1, len(values)):
        prev, curr = values[i - 1], values[i]
        if prev == 0:
            labels.append("N/A")
        elif prev < 0 and curr < 0:
            labels.append(f"{(abs(prev) - abs(curr)) / abs(prev) * 100:+.1f}%")
        elif prev < 0 and curr >= 0:
            labels.append("Turned +")
        elif prev > 0 and curr < 0:
            labels.append("Turned -")
        else:
            labels.append(f"{(curr / prev - 1) * 100:+.1f}%")
    return labels

AV_DAILY_LIMIT = 25  # Alpha Vantage free tier: 25 requests/day (resets at UTC midnight)
AV_USAGE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".av_usage.json")


def _av_today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def get_av_calls_used():
    """Return count of Alpha Vantage calls this app made today (UTC).
    Tracked locally since Alpha Vantage doesn't expose remaining quota."""
    try:
        with open(AV_USAGE_FILE) as f:
            rec = json.load(f)
        return rec.get("count", 0) if rec.get("date") == _av_today() else 0
    except Exception:
        return 0


def record_av_call():
    """Increment today's Alpha Vantage call counter (resets on a new UTC day)."""
    today = _av_today()
    count = get_av_calls_used()
    try:
        with open(AV_USAGE_FILE, "w") as f:
            json.dump({"date": today, "count": count + 1}, f)
    except Exception:
        pass

st.set_page_config(page_title="Stock Dashboard", layout="wide")

st.title("Stock Dashboard")
st.caption(f"Data as of {datetime.today().strftime('%B %d, %Y')}")
st.caption(
    "Charts show data for the last 5 years. The Stock Price History chart has its "
    "own selector if you want a different range for that chart."
)
# Placeholder filled at the end of the run so it reflects all API calls made
# during this render (Streamlit renders top-to-bottom).
av_usage_placeholder = st.empty()


@st.cache_data(ttl=3600, show_spinner=False)
def search_companies(query):
    """Type-ahead company/ticker search via Yahoo Finance's free search endpoint.
    Returns a list of (label, ticker) tuples for st_searchbox. Cached per query.
    Defined before its first use so module load never hits a NameError."""
    query = (query or "").strip()
    if not query:
        return []
    try:
        resp = requests.get(
            "https://query2.finance.yahoo.com/v1/finance/search",
            params={"q": query, "quotesCount": 10, "newsCount": 0},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=8,
        )
        resp.raise_for_status()
        results = []
        for q in resp.json().get("quotes", []):
            symbol = q.get("symbol")
            if not symbol or q.get("quoteType") != "EQUITY":
                continue
            name = q.get("shortname") or q.get("longname") or ""
            exch = q.get("exchDisp") or ""
            label = f"{name} ({symbol})" + (f" · {exch}" if exch else "")
            results.append((label, symbol))
        return results
    except Exception:
        return []


if "cmp_tickers" not in st.session_state:
    st.session_state.cmp_tickers = ["COST"]

picked = st_searchbox(
    search_companies,
    placeholder="Search a company name or ticker to add…",
    label="Add companies to compare",
    debounce=300,
    key="cmp_search",
)
if picked:
    picked = picked.upper()
    if picked not in st.session_state.cmp_tickers:
        st.session_state.cmp_tickers.append(picked)
# Editable/removable list of the selected tickers.
st.session_state.cmp_tickers = st.multiselect(
    "Selected companies",
    options=st.session_state.cmp_tickers,
    default=st.session_state.cmp_tickers,
)

# Force a fresh pull from every provider — useful when a value shows as N/A due
# to a transient rate limit and you don't want to wait for the cache to expire.
if st.button("🔄 Refresh data", help="Clear cached data and re-fetch from the providers"):
    st.session_state.pop("_fund_cache", None)
    st.cache_data.clear()  # clears the cross-session AV / FRED / price caches
    st.rerun()

range_map = {
    "1M": 30, "3M": 90, "6M": 180,
    "1Y": 365, "2Y": 730, "5Y": 1825, "10Y": 3650,
}
RANGE_OPTIONS = ["1M", "3M", "6M", "1Y", "2Y", "5Y", "10Y"]

# Every chart is pinned to a fixed 5-year window. Only the Stock Price History
# chart has its own range selector (rendered alongside that chart below).
time_range = "5Y"

tickers = [t.strip().upper() for t in st.session_state.cmp_tickers if t.strip()]

if not tickers:
    st.warning("Search for and add at least one company above.")
    st.stop()

end_date = datetime.today()
start_date = end_date - timedelta(days=range_map[time_range])

# Shared x-axis window used by Stock Price History, EPS Over Time, and P/E Over
# Time so they share the same time period and scale.
shared_x_range = [start_date, end_date]

# The Stock Price History chart can show a wider window than the shared 5Y range.
# Read its selector's value (the widget is created further down) up front so the
# single price-history fetch covers the widest range needed; switching within 5Y
# then requires no refetch.
price_range = st.session_state.get("price_range", "5Y")
price_fetch_start = end_date - timedelta(days=max(range_map["5Y"], range_map[price_range]))


# API keys from Streamlit secrets (set in .streamlit/secrets.toml locally and in
# the Streamlit Cloud dashboard under App Settings > Secrets).
ALPHAVANTAGE_API_KEY = st.secrets.get("ALPHAVANTAGE_API_KEY", "")
TWELVEDATA_API_KEY = st.secrets.get("TWELVEDATA_API_KEY", "")


@st.cache_data(ttl=600)
def fetch_price_history(ticker, start, end):
    """Daily price history. Twelve Data is primary (key-based, 800 calls/day,
    not IP-throttled like Yahoo); falls back to yfinance if no key or on error.
    Returns a DataFrame with a tz-naive DatetimeIndex and Close/Volume columns."""
    if TWELVEDATA_API_KEY and TWELVEDATA_API_KEY != "your_twelvedata_api_key_here":
        try:
            resp = requests.get(
                "https://api.twelvedata.com/time_series",
                params={
                    "symbol": ticker,
                    "interval": "1day",
                    "outputsize": 5000,
                    "start_date": start.strftime("%Y-%m-%d"),
                    "end_date": end.strftime("%Y-%m-%d"),
                    "apikey": TWELVEDATA_API_KEY,
                },
                timeout=15,
            )
            resp.raise_for_status()
            data = resp.json()
            if data.get("status") == "ok" and data.get("values"):
                df = pd.DataFrame(data["values"])
                df["datetime"] = pd.to_datetime(df["datetime"])
                df = df.set_index("datetime").sort_index()
                df["Close"] = pd.to_numeric(df["close"], errors="coerce")
                df["Volume"] = pd.to_numeric(df.get("volume"), errors="coerce")
                df = df.dropna(subset=["Close"])
                if not df.empty:
                    return df[["Close", "Volume"]]
        except Exception:
            pass
    # Fallback: yfinance (subject to Yahoo rate limits on shared cloud IPs).
    return yf.Ticker(ticker).history(start=start, end=end)


@st.cache_data(ttl=86400)  # 1 day; raises on failure so the failure isn't cached
def fetch_company_name(ticker):
    """Company name from Twelve Data's /quote endpoint (key-based, not IP-throttled).
    Used for the table header when Yahoo is throttled and we have no name from it."""
    if not TWELVEDATA_API_KEY or TWELVEDATA_API_KEY == "your_twelvedata_api_key_here":
        raise RuntimeError("no Twelve Data key")
    resp = requests.get(
        "https://api.twelvedata.com/quote",
        params={"symbol": ticker, "apikey": TWELVEDATA_API_KEY}, timeout=10,
    )
    resp.raise_for_status()
    name = resp.json().get("name")
    if not name:
        raise RuntimeError("no name returned")
    return name


def get_company_name(ticker):
    """Company name via Twelve Data, cached across sessions; None on failure."""
    try:
        return fetch_company_name(ticker)
    except Exception:
        return None


def fetch_av_eps(ticker):
    """Fetch full quarterly reported-EPS history from Alpha Vantage.
    Returns (series_or_None, status_message).

    Not memoized directly — get_av_eps() caches successes for hours but retries
    failures after ~60s, so a transient rate limit doesn't leave EPS / P/E N/A
    for the full TTL. Alpha Vantage signals problems with an 'Information',
    'Note', or 'Error Message' key instead of 'quarterlyEarnings' — we surface
    that text so the UI can explain why it fell back to yfinance."""
    if not ALPHAVANTAGE_API_KEY or ALPHAVANTAGE_API_KEY == "your_alphavantage_api_key_here":
        return None, "no API key configured"
    try:
        url = (
            f"https://www.alphavantage.co/query?function=EARNINGS"
            f"&symbol={ticker}&apikey={ALPHAVANTAGE_API_KEY}"
        )
        # This body only runs on a cache miss (i.e. a real network call), so
        # incrementing here counts genuine API usage against the daily quota.
        record_av_call()
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        quarters = data.get("quarterlyEarnings")
        if not quarters:
            # Surface AV's own message (rate limit, premium notice, bad symbol).
            note = data.get("Information") or data.get("Note") or data.get("Error Message")
            if note:
                return None, str(note)[:200]
            return None, "no quarterly data returned"
        df = pd.DataFrame(quarters)
        df["reportedEPS"] = pd.to_numeric(df["reportedEPS"], errors="coerce")
        df = df[df["reportedEPS"].notna()]
        if df.empty:
            return None, "no parseable EPS values"
        df["fiscalDateEnding"] = pd.to_datetime(df["fiscalDateEnding"])
        df = df.set_index("fiscalDateEnding").sort_index()
        return df["reportedEPS"].rename(ticker), "ok"
    except Exception as e:
        return None, f"request failed: {e}"


@st.cache_data(ttl=3600)  # 1h; raises on failure so the failure isn't cached
def _av_eps_cached(ticker):
    series, status = fetch_av_eps(ticker)
    if series is None:
        raise RuntimeError(status or "Alpha Vantage EPS unavailable")
    return series, status


def get_av_eps(ticker):
    """Cache a successful EPS series across sessions (process-level, so it survives
    browser reloads); a failure raises inside the cached call, so it is NOT cached
    and the next render retries. Returns (series, status)."""
    try:
        return _av_eps_cached(ticker)
    except Exception as e:
        return None, str(e)


def fetch_av_income_statement(ticker):
    """Quarterly income statement from Alpha Vantage — up to ~20 years of history,
    versus the ~5 quarters Yahoo's quarterly financials provide. Returns a
    DataFrame indexed by quarter-end date with numeric totalRevenue /
    operatingIncome / netIncome / grossProfit columns, or None on error.

    Not memoized directly: successes are cached (for hours) by get_av_income(),
    while failures — usually an Alpha Vantage 5/min or 25/day rate limit — are
    left uncached so the next render retries instead of sticking on the short
    Yahoo fallback."""
    if not ALPHAVANTAGE_API_KEY or ALPHAVANTAGE_API_KEY == "your_alphavantage_api_key_here":
        return None
    try:
        record_av_call()
        resp = requests.get(
            "https://www.alphavantage.co/query",
            params={"function": "INCOME_STATEMENT", "symbol": ticker, "apikey": ALPHAVANTAGE_API_KEY},
            timeout=15,
        )
        resp.raise_for_status()
        reports = resp.json().get("quarterlyReports")
        if not reports:
            return None
        df = pd.DataFrame(reports)
        df["fiscalDateEnding"] = pd.to_datetime(df["fiscalDateEnding"], errors="coerce")
        for col in ("totalRevenue", "operatingIncome", "netIncome", "grossProfit"):
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")
        df = df.dropna(subset=["fiscalDateEnding"]).set_index("fiscalDateEnding").sort_index()
        return df if not df.empty else None
    except Exception:
        return None


@st.cache_data(ttl=21600)  # 6h; raises on failure so the failure isn't cached
def _av_income_cached(ticker):
    df = fetch_av_income_statement(ticker)
    if df is None:
        raise RuntimeError("Alpha Vantage income unavailable")
    return df


def get_av_income(ticker):
    """Cache a successful income statement across sessions (process-level, so it
    survives browser reloads and is shared across the cloud instance). A failure
    raises inside the cached call, so it is NOT cached and the next render retries
    — the free tier's ~5-requests/minute limit otherwise leaves a different
    endpoint blank each reload. Returns the DataFrame or None."""
    try:
        return _av_income_cached(ticker)
    except Exception:
        return None


# Maps the income-statement row names used in the charts to Alpha Vantage's
# quarterly field names, so charts can prefer AV's deep history over Yahoo's.
_AV_INCOME_MAP = {
    "Total Revenue": "totalRevenue",
    "Operating Income": "operatingIncome",
    "Net Income": "netIncome",
}


def quarterly_income_series(data, row_name):
    """Quarterly series for an income-statement line, preferring Alpha Vantage
    (deep history) and falling back to Yahoo's quarterly financials (~5 quarters)."""
    av = data.get("av_income")
    av_col = _AV_INCOME_MAP.get(row_name)
    if av is not None and av_col and av_col in av.columns:
        s = av[av_col].dropna().sort_index()
        if not s.empty:
            return s
    qf = data.get("quarterly_financials")
    if qf is not None and not qf.empty and row_name in qf.index:
        s = qf.loc[row_name].dropna().sort_index()
        if not s.empty:
            return s
    return None


def _is_empty(val):
    """True if a fetched value is missing/blank (None, empty DataFrame/Series,
    empty dict/list). Used to decide whether a retry or fallback is needed."""
    if val is None:
        return True
    if hasattr(val, "empty"):
        return bool(val.empty)
    return not val


def _fetch_with_retry(fn, attempts=3, base_delay=0.6):
    """Call fn() up to `attempts` times with exponential backoff, returning the
    first non-empty result (or None). Yahoo's throttling is bursty, so a brief
    retry often succeeds where the first call was rejected with a 429."""
    for i in range(attempts):
        try:
            val = fn()
            if not _is_empty(val):
                return val
        except Exception:
            pass
        if i < attempts - 1:
            time.sleep(base_delay * (2 ** i))
    return None


def _info_has_fundamentals(info):
    """True only if `info` actually carries the headline metrics the Key
    Fundamentals table needs. A throttled Yahoo response can be a *non-empty*
    dict that still lacks all of these — that case must trigger the Alpha
    Vantage fallback, not be accepted as good data (the cause of N/A tables)."""
    if not info:
        return False
    return any(
        info.get(k) is not None
        for k in ("marketCap", "trailingPE", "trailingEps", "totalRevenue")
    )


def fetch_fundamentals(ticker):
    """Fetch yfinance fundamentals for one ticker. NEVER raises.

    `info` drives the Key Fundamentals table and is fetched with a short
    retry/backoff. If Yahoo keeps throttling the shared cloud IP, the table is
    rebuilt downstream by reconstruct_fundamentals() from still-free sources —
    Alpha Vantage's OVERVIEW endpoint that used to serve as the fallback is now
    premium-only. Statement-level data (financials, balance sheet, earnings
    dates) is fetched once and left empty if throttled. `info_source` records
    where the table data came from."""
    out = {
        "info": {}, "financials": None, "quarterly_financials": None,
        "income_stmt": None, "earnings_dates": None, "balance_sheet": None,
        "info_source": None,
    }
    try:
        stock = yf.Ticker(ticker)
    except Exception:
        stock = None

    if stock is not None:
        info = _fetch_with_retry(lambda: stock.info) or {}
        out["info"] = info  # may be partial; reconstructed downstream if needed
        if _info_has_fundamentals(info):
            out["info_source"] = "Yahoo Finance"
        getters = {
            "financials": lambda: stock.financials,
            "quarterly_financials": lambda: stock.quarterly_financials,
            "income_stmt": lambda: stock.income_stmt,
            "balance_sheet": lambda: stock.balance_sheet,
            "earnings_dates": lambda: stock.get_earnings_dates(limit=60),
        }
        for key, fn in getters.items():
            try:
                val = fn()
                if not _is_empty(val):
                    out[key] = val
            except Exception:
                pass
    return out


def reconstruct_fundamentals(info, av_eps, av_income, hist, ticker):
    """Rebuild the Key Fundamentals fields from still-free sources when Yahoo is
    throttled (its paid OVERVIEW fallback is no longer available): Alpha Vantage
    EARNINGS (TTM EPS) and INCOME_STATEMENT (TTM revenue, net income, YoY growth),
    plus the Twelve Data price history already fetched (current price, 52-week
    range). Fills only missing fields of `info` and returns the merged dict.

    Market cap, forward P/E, forward EPS and dividend yield have no free source,
    so they stay N/A; EPS/P/E use Alpha Vantage's *reported* figures, which can
    differ from Yahoo's GAAP values. Adds no API calls — it reuses data the
    charts already fetched."""
    info = dict(info or {})

    # Current price + trailing 52-week range from the price history on hand.
    if hist is not None and not hist.empty and "Close" in hist:
        close = hist["Close"].dropna()
        if not close.empty:
            info.setdefault("currentPrice", float(close.iloc[-1]))
            idx = close.index.tz_localize(None) if close.index.tz is not None else close.index
            year = close[idx >= (idx.max() - pd.Timedelta(days=365))]
            if not year.empty:
                info.setdefault("fiftyTwoWeekHigh", float(year.max()))
                info.setdefault("fiftyTwoWeekLow", float(year.min()))

    # TTM reported EPS and a derived P/E from Alpha Vantage EARNINGS.
    if av_eps is not None and not av_eps.empty and len(av_eps) >= 4:
        ttm_eps = float(av_eps.sort_index().iloc[-4:].sum())
        info.setdefault("trailingEps", ttm_eps)
        price = info.get("currentPrice")
        if price and ttm_eps > 0:
            info.setdefault("trailingPE", price / ttm_eps)

    # TTM revenue / net income / margin and YoY growth from AV INCOME_STATEMENT.
    if av_income is not None and not av_income.empty:
        def ttm(col, quarters_back=0):
            if col not in av_income.columns:
                return None
            s = av_income[col].dropna().sort_index()
            end = len(s) - quarters_back
            start = end - 4
            return float(s.iloc[start:end].sum()) if start >= 0 and end - start == 4 else None
        rev, ni = ttm("totalRevenue"), ttm("netIncome")
        if rev:
            info.setdefault("totalRevenue", rev)
            if ni is not None:
                info.setdefault("profitMargins", ni / rev)
            rev_prior = ttm("totalRevenue", quarters_back=4)
            if rev_prior:
                info.setdefault("_av_revenue_growth_yoy", rev / rev_prior - 1)
        ni_prior = ttm("netIncome", quarters_back=4)
        if ni is not None and ni_prior and ni_prior > 0:
            info.setdefault("_av_earnings_growth_yoy", ni / ni_prior - 1)

    # Name fallback (Yahoo didn't supply one): use Twelve Data's company name so
    # the header reads "CrowdStrike Holdings, Inc. (CRWD)" rather than "CRWD (CRWD)".
    if not info.get("shortName"):
        info["shortName"] = info.get("longName") or get_company_name(ticker) or ticker
    return info


def get_fundamentals(ticker):
    """Completeness-aware cache around fetch_fundamentals().

    A *complete* result (the table's headline metrics are present) is cached for
    COMPLETE_TTL; an *incomplete* one (Yahoo and Alpha Vantage both throttled at
    fetch time) is cached only briefly so the next render retries instead of
    serving stale N/A for the full TTL. This is what stops a transient rate-limit
    from "sticking" for minutes. The long TTL on good data also caps Alpha Vantage
    usage well under the 25/day free-tier limit."""
    COMPLETE_TTL = 3600   # good fundamentals change slowly
    FAILED_TTL = 45       # retry soon after a throttled fetch
    cache = st.session_state.setdefault("_fund_cache", {})
    entry = cache.get(ticker)
    if entry:
        ttl = COMPLETE_TTL if entry["complete"] else FAILED_TTL
        if time.time() - entry["ts"] < ttl:
            return entry["data"]
    data = fetch_fundamentals(ticker)
    cache[ticker] = {
        "data": data,
        "ts": time.time(),
        "complete": _info_has_fundamentals(data.get("info")),
    }
    return data


def build_eps_series(data):
    """Return (eps_series, is_quarterly, source_label) using the longest source.

    Priority:
      1. Alpha Vantage - long quarterly history (20+ yrs), works on Cloud.
                     Requires ALPHAVANTAGE_API_KEY in Streamlit secrets.
      2. yfinance get_earnings_dates - long quarterly history but often blocked
                     from datacenter IPs (Streamlit Cloud).
      3. income_stmt (annual) - ~4 yrs, reliable fallback on Cloud.
                     Already a 12-month figure — must NOT be re-rolled for TTM."""
    # 1. Alpha Vantage
    av = data.get("av_eps")
    if av is not None and not av.empty:
        return av, True, "Alpha Vantage (quarterly)"

    # 2. yfinance get_earnings_dates
    ed = data["earnings_dates"]
    if ed is not None and not ed.empty and "Reported EPS" in ed.columns:
        s = ed["Reported EPS"].dropna().sort_index()
        s.index = s.index.tz_localize(None) if s.index.tz is None else s.index.tz_convert(None)
        if not s.empty:
            return s, True, "yfinance earnings dates (quarterly)"

    # 3. Annual income statement
    ist = data["income_stmt"]
    if ist is not None and not ist.empty and "Diluted EPS" in ist.index:
        s = ist.loc["Diluted EPS"].dropna().sort_index()
        if not s.empty:
            return s, False, "yfinance income statement (annual fallback)"

    return None, True, "unavailable"


with st.spinner("Fetching stock data..."):
    stock_data = {}
    failed = []
    degraded = []          # statement-level charts throttled (revenue/net income/debt)
    reconstructed = []     # table rebuilt from Alpha Vantage + Twelve Data (Yahoo down)
    incomplete = []        # table N/A: Yahoo AND Alpha Vantage both unavailable
    for ticker in tickers:
        hist = fetch_price_history(ticker, price_fetch_start, end_date)
        if hist is None or hist.empty:
            failed.append(ticker)
            continue
        fund = get_fundamentals(ticker)
        info = dict(fund.get("info") or {})
        info_source = fund.get("info_source")

        # Alpha Vantage data shared with the EPS / income charts (already cached,
        # so reusing it for the fallback below adds no extra API calls).
        av_series, av_status = get_av_eps(ticker)
        av_income = get_av_income(ticker)

        # Yahoo throttled and its paid OVERVIEW fallback is gone — rebuild the
        # table from the still-free sources we already have in hand.
        if not _info_has_fundamentals(info):
            info = reconstruct_fundamentals(info, av_series, av_income, hist, ticker)
            if _info_has_fundamentals(info):
                info_source = "Reconstructed"

        if not _info_has_fundamentals(info):
            incomplete.append(ticker)
        elif info_source == "Reconstructed":
            reconstructed.append(ticker)

        fund = {**fund, "info": info, "info_source": info_source}
        # Statement-level data feeds the revenue/net income/debt charts; if Yahoo
        # throttled it, those degrade even when the table itself is rebuilt.
        if fund.get("financials") is None:
            degraded.append(ticker)
        stock_data[ticker] = {"history": hist, **fund}
        stock_data[ticker]["av_eps"] = av_series
        stock_data[ticker]["av_status"] = av_status
        stock_data[ticker]["av_income"] = av_income

if failed:
    st.error(
        "Could not fetch price data for: " + ", ".join(failed)
        + ". This is usually a temporary rate limit — wait a minute and refresh."
    )

if not stock_data:
    st.warning("No valid stock data found. Check your ticker symbols.")
    st.stop()

if incomplete:
    st.warning(
        "Key Fundamentals are temporarily incomplete for: " + ", ".join(incomplete)
        + " — Yahoo Finance and Alpha Vantage are both rate-limited right now. "
        "This usually clears within a minute; press **🔄 Refresh data** above to retry."
    )

if reconstructed:
    st.info(
        "Key Fundamentals for " + ", ".join(reconstructed)
        + " are rebuilt from Alpha Vantage + Twelve Data because Yahoo Finance is "
        "rate-limiting. Market cap, forward P/E, forward EPS and dividend yield "
        "aren't available from those free sources (shown as N/A), and EPS / P/E "
        "use reported figures that may differ slightly from Yahoo's."
    )

if degraded:
    st.warning(
        "Statement-level charts (revenue & net income history, debt-to-equity) "
        "are temporarily limited for: " + ", ".join(degraded)
        + " — Yahoo Finance is rate-limiting. Price, P/E, EPS, and the Key "
        "Fundamentals table still work. Refresh in a minute to load the rest."
    )


def ticker_label(ticker, info=None):
    """Return 'Company Name (TICKER)' for chart legends, or just the ticker
    if no company name is available."""
    if info is None:
        info = stock_data.get(ticker, {}).get("info", {}) or {}
    name = info.get("shortName") or info.get("longName")
    return f"{name} ({ticker})" if name else ticker


def max_drawdown_stats(close, start=None):
    """Largest peak-to-trough decline of a daily close series (optionally only
    from `start`), the date of the trough, and the number of months from the
    trough until the price first regains its prior peak (None = not yet
    recovered). Returns None if there isn't enough data."""
    s = close.dropna().sort_index()
    if getattr(s.index, "tz", None) is not None:
        s.index = s.index.tz_localize(None)
    if start is not None:
        s = s[s.index >= start]
    if len(s) < 2:
        return None
    running_max = s.cummax()
    drawdown = s / running_max - 1.0
    trough_date = drawdown.idxmin()
    peak_value = float(s.loc[:trough_date].max())  # the prior peak to recover to
    after = s[s.index > trough_date]
    regained = after[after >= peak_value]
    months = (regained.index[0] - trough_date).days / 30.44 if not regained.empty else None
    return {"max_dd": float(drawdown.min()), "trough_date": trough_date, "months": months}


# --- Key Metrics Table ---
st.header("Key Fundamentals")

metrics_rows = []
for ticker, data in stock_data.items():
    info = data["info"]
    current_price = info.get("currentPrice") or info.get("regularMarketPrice")
    high_52w = info.get("fiftyTwoWeekHigh")
    low_52w = info.get("fiftyTwoWeekLow")
    pct_from_high = ((current_price / high_52w) - 1) * 100 if current_price and high_52w else None
    pct_from_low = ((current_price / low_52w) - 1) * 100 if current_price and low_52w else None

    financials = data["financials"]
    rev_growth = None
    earnings_growth = None
    if financials is not None and not financials.empty:
        if "Total Revenue" in financials.index:
            rev_sorted = financials.loc["Total Revenue"].dropna().sort_index()
            if len(rev_sorted) >= 2:
                rev_growth = (rev_sorted.iloc[-1] / rev_sorted.iloc[-2]) - 1
        if "Net Income" in financials.index:
            ni_sorted = financials.loc["Net Income"].dropna().sort_index()
            if len(ni_sorted) >= 2 and ni_sorted.iloc[-2] != 0:
                earnings_growth = (ni_sorted.iloc[-1] / ni_sorted.iloc[-2]) - 1

    # Fall back to Alpha Vantage's quarterly YoY growth when annual income-
    # statement data is throttled (keeps these columns from going N/A).
    if rev_growth is None:
        rev_growth = info.get("_av_revenue_growth_yoy")
    if earnings_growth is None:
        earnings_growth = info.get("_av_earnings_growth_yoy")

    # Max drawdown over the shared 5-year window (pre-formatted as strings so the
    # numeric column formatters below leave them untouched).
    dd = max_drawdown_stats(data["history"]["Close"], start=start_date)
    if dd:
        max_dd_str = f"{dd['max_dd'] * 100:.1f}%"
        dd_date_str = dd["trough_date"].strftime("%b %d, %Y")
        recover_str = f"{dd['months']:.1f}" if dd["months"] is not None else "Not yet recovered"
    else:
        max_dd_str = dd_date_str = recover_str = "N/A"

    metrics_rows.append({
        "Ticker": ticker,
        "Company": info.get("shortName", "N/A"),
        "Market Cap": info.get("marketCap"),
        "P/E Ratio": info.get("trailingPE"),
        "Forward P/E": info.get("forwardPE"),
        "EPS (TTM)": info.get("trailingEps"),
        "Forward EPS *": info.get("forwardEps"),
        "Earnings Growth (YoY)": earnings_growth,
        "Revenue (TTM)": info.get("totalRevenue"),
        "Revenue Growth (YoY)": rev_growth,
        "Profit Margin": info.get("profitMargins"),
        "Dividend Yield": info.get("trailingAnnualDividendYield"),
        "% From 52W High": pct_from_high,
        "% From 52W Low": pct_from_low,
        "Max Drawdown (5Y)": max_dd_str,
        "Max Drawdown Date": dd_date_str,
        "Months to Recover": recover_str,
    })

metrics_df = pd.DataFrame(metrics_rows).set_index("Ticker")


def fmt_large_number(val):
    if pd.isna(val) or val is None:
        return "N/A"
    if abs(val) >= 1e12:
        return f"${val / 1e12:.2f}T"
    if abs(val) >= 1e9:
        return f"${val / 1e9:.2f}B"
    if abs(val) >= 1e6:
        return f"${val / 1e6:.2f}M"
    return f"${val:,.0f}"


def fmt_pct(val):
    if pd.isna(val) or val is None:
        return "N/A"
    return f"{val * 100:.2f}%"


def fmt_number(val, prefix="", decimals=2):
    if pd.isna(val) or val is None:
        return "N/A"
    return f"{prefix}{val:,.{decimals}f}"


display_df = metrics_df.copy()
display_df["Market Cap"] = display_df["Market Cap"].apply(fmt_large_number)
display_df["Revenue (TTM)"] = display_df["Revenue (TTM)"].apply(fmt_large_number)
display_df["P/E Ratio"] = display_df["P/E Ratio"].apply(lambda x: fmt_number(x, decimals=1))
display_df["Forward P/E"] = display_df["Forward P/E"].apply(lambda x: fmt_number(x, decimals=1))
display_df["EPS (TTM)"] = display_df["EPS (TTM)"].apply(lambda x: fmt_number(x, prefix="$"))
display_df["Forward EPS *"] = display_df["Forward EPS *"].apply(lambda x: fmt_number(x, prefix="$"))
display_df["Earnings Growth (YoY)"] = display_df["Earnings Growth (YoY)"].apply(fmt_pct)
display_df["Revenue Growth (YoY)"] = display_df["Revenue Growth (YoY)"].apply(fmt_pct)
display_df["Profit Margin"] = display_df["Profit Margin"].apply(fmt_pct)
display_df["Dividend Yield"] = display_df["Dividend Yield"].apply(fmt_pct)
display_df["% From 52W High"] = display_df["% From 52W High"].apply(lambda x: fmt_number(x, decimals=1) + "%" if x is not None and not pd.isna(x) else "N/A")
display_df["% From 52W Low"] = display_df["% From 52W Low"].apply(lambda x: fmt_number(x, decimals=1) + "%" if x is not None and not pd.isna(x) else "N/A")

transposed_df = display_df.T
transposed_df.columns = [f"{display_df.loc[t, 'Company']} ({t})" for t in transposed_df.columns]
transposed_df = transposed_df.drop("Company")
transposed_df = transposed_df.rename(index={"Forward P/E": "Forward P/E *"})

html = '<table style="width:100%; border-collapse:collapse;">'
html += '<tr style="border-bottom:2px solid #ddd;"><th style="text-align:left; padding:8px;"></th>'
for col in transposed_df.columns:
    html += f'<th style="text-align:center; padding:8px;">{col}</th>'
html += '</tr>'
for row_label, row_data in transposed_df.iterrows():
    html += f'<tr style="border-bottom:1px solid #eee;"><td style="text-align:left; padding:8px; font-weight:600;">{row_label}</td>'
    for val in row_data:
        html += f'<td style="text-align:center; padding:8px;">{val}</td>'
    html += '</tr>'
html += '</table>'
st.markdown(html, unsafe_allow_html=True)

# Forward P/E source note: it's current price / analyst consensus forward EPS.
analyst_parts = []
for ticker, data in stock_data.items():
    n = data["info"].get("numberOfAnalystOpinions")
    analyst_parts.append(f"{ticker}: {n} analysts" if n else f"{ticker}: count N/A")
st.caption(
    "\\* Forward EPS is the analyst consensus forward EPS estimate (Yahoo Finance); "
    "Forward P/E = current price ÷ Forward EPS. Based on "
    + "; ".join(analyst_parts) + "."
)
st.caption(
    "Max Drawdown is the largest peak-to-trough decline in daily close over the "
    "last 5 years, dated at the trough; Months to Recover counts from the trough "
    "until the price first regains its prior peak (\"Not yet recovered\" if it hasn't)."
)

# --- Price Chart ---
st.header("Stock Price History")

price_col_opts, price_col_range = st.columns([3, 1])
with price_col_range:
    # key="price_range" lets the fetch above size its window to this selection.
    price_range = st.selectbox(
        "Time range (this chart only)",
        RANGE_OPTIONS,
        index=RANGE_OPTIONS.index("5Y"),
        key="price_range",
    )
with price_col_opts:
    normalize = st.checkbox("Normalize prices (% change from start)", value=len(tickers) > 1)

price_start_date = end_date - timedelta(days=range_map[price_range])
price_x_range = [price_start_date, end_date]

fig_price = go.Figure()
for ticker, data in stock_data.items():
    hist = data["history"]
    if hist is None or len(hist) == 0:
        continue
    # Slice to this chart's own window before computing % change, so "from start"
    # is measured from the start of the selected range — not the full fetch.
    idx = hist.index.tz_localize(None) if hist.index.tz is not None else hist.index
    mask = idx >= price_start_date
    x_dates = idx[mask]
    closes = hist["Close"][mask]
    if len(closes) == 0:
        continue
    pct_change = (closes.iloc[-1] / closes.iloc[0] - 1) * 100
    label = f"{ticker_label(ticker)}: {pct_change:+.1f}%"
    if normalize:
        values = (closes / closes.iloc[0] - 1) * 100
        fig_price.add_trace(go.Scatter(
            x=x_dates, y=values, mode="lines", name=label,
        ))
    else:
        fig_price.add_trace(go.Scatter(
            x=x_dates, y=closes, mode="lines", name=label,
        ))

fig_price.update_layout(
    yaxis_title="% Change" if normalize else "Price (USD)",
    xaxis_title="Date",
    hovermode="x unified",
    height=500,
    template="plotly_white",
    xaxis=dict(range=price_x_range, type="date"),
)
render_chart(fig_price)

# --- EPS Over Time ---
st.header("EPS Over Time (Quarterly, Reported)")

fig_eps = go.Figure()
eps_any = False
eps_all_quarterly = True
for ticker, data in stock_data.items():
    eps_series, is_quarterly, _ = build_eps_series(data)
    if eps_series is None or eps_series.empty:
        continue
    eps_series = eps_series.sort_index()
    eps_win = eps_series[(eps_series.index >= start_date) & (eps_series.index <= end_date)]
    if eps_win.empty:
        continue
    eps_any = True
    eps_all_quarterly = eps_all_quarterly and is_quarterly
    fig_eps.add_trace(go.Bar(
        x=eps_win.index,
        y=eps_win.values,
        name=ticker_label(ticker),
        text=growth_labels(eps_win.values),  # % growth vs the prior quarter
        textposition="outside",
    ))

fig_eps.update_layout(
    yaxis_title="Reported EPS ($)",
    xaxis_title="Quarter",
    barmode="group",
    height=400,
    template="plotly_white",
    margin=dict(t=40),
    yaxis=dict(autorange=True, rangemode="tozero"),
    xaxis=dict(range=shared_x_range, type="date"),
)
fig_eps.update_yaxes(automargin=True, ticksuffix="  ")
fig_eps.update_traces(cliponaxis=False)
render_chart(fig_eps)
if eps_any:
    _eps_cap = ("Quarterly reported EPS (Alpha Vantage, with yfinance fallback); "
                "labels show growth from the prior quarter.")
    if not eps_all_quarterly:
        _eps_cap += " Some companies fall back to annual EPS where quarterly data is unavailable."
    st.caption(_eps_cap)
else:
    st.caption(
        "Quarterly EPS is unavailable right now — Yahoo Finance / Alpha Vantage "
        "are rate-limiting. Press 🔄 Refresh data above to retry."
    )

# --- P/E Over Time ---
st.header("P/E Ratio Over Time")

fig_pe = go.Figure()
for ticker, data in stock_data.items():
    hist = data["history"]
    if hist.empty:
        continue
    eps_data, is_quarterly, _ = build_eps_series(data)
    if eps_data is not None and not eps_data.empty:
        eps_data = eps_data.sort_index()
        # Quarterly EPS must be summed over 4 quarters for a TTM figure; annual
        # EPS is already a 12-month figure and is used as-is.
        ttm_eps = eps_data.rolling(4).sum().dropna() if is_quarterly else eps_data
        if len(ttm_eps) < 1:
            continue
        hist_dates = hist.index.tz_localize(None) if hist.index.tz else hist.index
        pe_series = []
        for trade_date, price in zip(hist_dates, hist["Close"]):
            past_eps = ttm_eps[ttm_eps.index <= trade_date]
            if len(past_eps) > 0 and past_eps.iloc[-1] > 0:
                pe_series.append({"date": trade_date, "pe": price / past_eps.iloc[-1]})
        if pe_series:
            pe_df = pd.DataFrame(pe_series)
            smoothed = pe_df["pe"].rolling(pe_smooth_window(time_range), min_periods=1).mean()
            fig_pe.add_trace(go.Scatter(
                x=pe_df["date"], y=smoothed,
                mode="lines", name=ticker_label(ticker),
            ))

fig_pe.update_layout(
    yaxis_title="P/E Ratio",
    xaxis_title="Date",
    hovermode="x unified",
    height=400,
    template="plotly_white",
    xaxis=dict(range=shared_x_range, type="date"),
)
render_chart(fig_pe)
st.caption(f"P/E line smoothed with a {pe_smooth_window(time_range)}-trading-day rolling average.")

# --- Revenue & Earnings Charts ---
st.header("Revenue & Earnings")


def quarterly_bar_chart(row_name, y_title):
    """Grouped quarterly bar chart of a single income-statement line (Alpha
    Vantage deep history, Yahoo fallback), with growth-vs-prior-quarter labels.
    Returns True if any company had data."""
    fig = go.Figure()
    any_data = False
    for ticker, data in stock_data.items():
        s = quarterly_income_series(data, row_name)
        if s is None:
            continue
        s = s[(s.index >= start_date) & (s.index <= end_date)]
        if s.empty:
            continue
        any_data = True
        fig.add_trace(go.Bar(
            x=s.index,
            y=s.values,
            name=ticker_label(ticker),
            text=growth_labels(s.values),  # % change vs the prior quarter
            textposition="outside",
        ))
    fig.update_layout(
        yaxis_title=y_title,
        xaxis_title="Quarter",
        barmode="group",
        height=380,
        template="plotly_white",
        margin=dict(t=40),
        yaxis=dict(autorange=True, rangemode="tozero"),
        xaxis=dict(range=shared_x_range, type="date"),
    )
    fig.update_yaxes(automargin=True, ticksuffix="  ")
    fig.update_traces(cliponaxis=False)
    render_chart(fig)
    return any_data

st.subheader("Quarterly Revenue")
quarterly_bar_chart("Total Revenue", "Revenue (USD)")
st.subheader("Quarterly Operating Income")
_op_ok = quarterly_bar_chart("Operating Income", "Operating Income (USD)")
st.subheader("Quarterly Net Income")
quarterly_bar_chart("Net Income", "Net Income (USD)")

_re_cap = ("Quarterly figures from the income statement (Alpha Vantage, with Yahoo "
           "Finance fallback); labels show growth from the prior quarter.")
if not _op_ok:
    _re_cap += " Operating income isn't reported for some companies."
st.caption(_re_cap)

# Operating income vs net income for a single, user-selected company.
st.subheader("Operating Income vs Net Income")
_oi_options = list(stock_data.keys())
# Drop a stale saved selection (e.g. a company that was removed) so the widget
# doesn't error trying to restore a value no longer in the options.
if st.session_state.get("oi_ni_ticker") not in _oi_options:
    st.session_state.pop("oi_ni_ticker", None)
oi_ni_ticker = st.selectbox("Company", _oi_options, key="oi_ni_ticker")

_oi_data = stock_data.get(oi_ni_ticker, {})
fig_oi_ni = go.Figure()
_oi_ni_any = False
for row_name, color in [("Operating Income", "#1f77b4"), ("Net Income", "#2ca02c")]:
    s = quarterly_income_series(_oi_data, row_name)
    if s is None:
        continue
    s = s[(s.index >= start_date) & (s.index <= end_date)]
    if s.empty:
        continue
    _oi_ni_any = True
    fig_oi_ni.add_trace(go.Bar(
        x=s.index, y=s.values, name=row_name, marker_color=color,
        text=growth_labels(s.values),  # % change vs the prior quarter
        textposition="outside",
    ))

if _oi_ni_any:
    fig_oi_ni.update_layout(
        yaxis_title="USD",
        xaxis_title="Quarter",
        barmode="group",
        height=400,
        template="plotly_white",
        margin=dict(t=40),
        yaxis=dict(autorange=True, rangemode="tozero"),
        xaxis=dict(range=shared_x_range, type="date"),
    )
    fig_oi_ni.update_yaxes(automargin=True, ticksuffix="  ")
    fig_oi_ni.update_traces(cliponaxis=False)
    render_chart(fig_oi_ni)
    st.caption(f"Quarterly operating income vs net income for {ticker_label(oi_ni_ticker)} "
               "(Alpha Vantage, with Yahoo Finance fallback); labels show growth from the prior quarter.")
else:
    st.caption(f"Operating/net income is unavailable for {oi_ni_ticker} right now — try 🔄 Refresh data above.")

# --- Total Debt ---
st.header("Total Debt to Equity")

fig_debt = go.Figure()
for ticker, data in stock_data.items():
    bs = data["balance_sheet"]
    if bs is not None and not bs.empty and "Total Debt" in bs.index:
        debt = bs.loc["Total Debt"].dropna().sort_index()
        labels = []
        for date in debt.index:
            equity = None
            if "Stockholders Equity" in bs.index:
                eq_val = bs.loc["Stockholders Equity"].get(date)
                if pd.notna(eq_val) and eq_val != 0:
                    equity = eq_val
            if equity is not None:
                de_ratio = debt[date] / equity
                labels.append(f"D/E: {de_ratio:.2f}")
            else:
                labels.append("")
        fig_debt.add_trace(go.Bar(
            x=debt.index.strftime("%Y"),
            y=debt.values,
            name=ticker_label(ticker),
            text=labels,
            textposition="outside",
        ))

fig_debt.update_layout(
    yaxis_title="Total Debt (USD)",
    barmode="group",
    height=400,
    template="plotly_white",
    margin=dict(t=40),
    yaxis=dict(autorange=True, rangemode="tozero"),
)
fig_debt.update_yaxes(automargin=True, ticksuffix="  ")
fig_debt.update_traces(cliponaxis=False)
render_chart(fig_debt)
st.caption("A D/E ratio greater than 1.0 generally indicates debt exceeds equity.")

# --- Profit Margin Over Time ---
st.header("Profit Margin Over Time")

_margin_colors = px.colors.qualitative.Plotly
fig_margin = go.Figure()
for i, (ticker, data) in enumerate(stock_data.items()):
    financials = data["financials"]
    if financials is None or financials.empty or "Total Revenue" not in financials.index:
        continue
    revenue = financials.loc["Total Revenue"].dropna().sort_index()
    color = _margin_colors[i % len(_margin_colors)]

    # Net margin (solid line, with year-over-year growth labels).
    if "Net Income" in financials.index:
        ni = financials.loc["Net Income"].dropna().sort_index()
        idx = revenue.index.intersection(ni.index)
        nm = ((ni[idx] / revenue[idx]) * 100)
        nm = nm[(nm.index >= start_date) & (nm.index <= end_date)].sort_index()
        if len(nm) > 0:
            fig_margin.add_trace(go.Scatter(
                x=nm.index, y=nm.values, mode="lines+markers+text",
                text=growth_labels(nm.values), textposition="top center",
                name=f"{ticker} — Net Margin",
                line=dict(color=color),
            ))

    # Operating margin (dashed line, same color as the company's net margin).
    if "Operating Income" in financials.index:
        oi = financials.loc["Operating Income"].dropna().sort_index()
        idx = revenue.index.intersection(oi.index)
        om = ((oi[idx] / revenue[idx]) * 100)
        om = om[(om.index >= start_date) & (om.index <= end_date)].sort_index()
        if len(om) > 0:
            fig_margin.add_trace(go.Scatter(
                x=om.index, y=om.values, mode="lines+markers",
                name=f"{ticker} — Operating Margin",
                line=dict(color=color, dash="dash"),
            ))

fig_margin.update_layout(
    yaxis_title="Margin (%)",
    xaxis_title="Date",
    height=400,
    template="plotly_white",
    margin=dict(t=40),
    xaxis=dict(range=shared_x_range, type="date"),
)
fig_margin.update_traces(cliponaxis=False)
render_chart(fig_margin)
st.caption(
    "Annual margins (Yahoo Finance): net margin (solid) = Net Income ÷ Revenue; "
    "operating margin (dashed) = Operating Income ÷ Revenue. Labels show the "
    "year-over-year change in net margin."
)

# --- Quarterly Revenue Trend ---
st.header("Quarterly Revenue Trend")

fig_qrev = go.Figure()
for ticker, data in stock_data.items():
    q_revenue = quarterly_income_series(data, "Total Revenue")
    if q_revenue is None:
        continue
    q_revenue = q_revenue[(q_revenue.index >= start_date) & (q_revenue.index <= end_date)].sort_index()
    if len(q_revenue) > 0:
        fig_qrev.add_trace(go.Scatter(
            x=q_revenue.index,
            y=q_revenue.values,
            mode="lines+markers+text",
            text=growth_labels(q_revenue.values),
            textposition="top center",
            name=ticker_label(ticker),
        ))

fig_qrev.update_layout(
    yaxis_title="Revenue (USD)",
    xaxis_title="Quarter",
    height=400,
    template="plotly_white",
    margin=dict(t=40),
    xaxis=dict(range=shared_x_range, type="date"),
)
fig_qrev.update_traces(cliponaxis=False)
render_chart(fig_qrev)
st.caption(
    "Quarterly revenue (Alpha Vantage, with Yahoo Finance fallback); labels show "
    "growth from the prior quarter."
)

# --- Dividend Yield Comparison ---
st.header("Dividend Comparison")

div_data = []
for ticker, data in stock_data.items():
    info = data["info"]
    div_data.append({
        "Ticker": ticker,
        "Label": ticker_label(ticker, info),
        "Dividend Yield (%)": (info.get("trailingAnnualDividendYield") or 0) * 100,
        "Dividend Rate ($)": info.get("dividendRate") or 0,
        "Payout Ratio (%)": (info.get("payoutRatio") or 0) * 100,
    })

div_df = pd.DataFrame(div_data)

if div_df["Dividend Yield (%)"].sum() > 0:
    dcol1, dcol2 = st.columns(2)
    with dcol1:
        fig_dy = px.bar(
            div_df, x="Ticker", y="Dividend Yield (%)",
            color="Label", title="Dividend Yield",
            template="plotly_white",
        )
        fig_dy.update_layout(height=350, legend_title_text="")
        render_chart(fig_dy)

    with dcol2:
        fig_pr = px.bar(
            div_df, x="Ticker", y="Payout Ratio (%)",
            color="Label", title="Payout Ratio",
            template="plotly_white",
        )
        fig_pr.update_layout(height=350, legend_title_text="")
        render_chart(fig_pr)
else:
    st.info("None of the selected stocks currently pay dividends.")

# --- Single-Company Deep Dive: Price + P/E + EPS (stacked panels) ---
st.header("Drivers of Stock Price (EPS x P/E)")
st.caption("Price, P/E, and EPS for one company over its own selected period.")

dd_col_input, dd_col_range = st.columns([3, 1])
with dd_col_input:
    dd_picked = st_searchbox(
        search_companies,
        placeholder="Search a company name or ticker…",
        label="Company for the combined view",
        debounce=300,
        key="deep_dive_search",
    )
    if dd_picked:
        st.session_state.dd_ticker = dd_picked.upper()
    deep_ticker_input = st.session_state.get("dd_ticker", tickers[0] if tickers else "COST")
    st.caption(f"Showing: **{deep_ticker_input}**")
with dd_col_range:
    dd_time_range = st.selectbox(
        "Time range",
        ["1M", "3M", "6M", "1Y", "2Y", "5Y", "10Y"],
        index=5,
        key="deep_dive_range",
    )

dd_end_date = datetime.today()
dd_start_date = dd_end_date - timedelta(days=range_map[dd_time_range])
dd_x_range = [dd_start_date, dd_end_date]

if deep_ticker_input:
    dd_hist = fetch_price_history(deep_ticker_input, dd_start_date, dd_end_date)

    if dd_hist is not None and not dd_hist.empty:
        dd_fund = get_fundamentals(deep_ticker_input)
        dd_info = dd_fund["info"]
        dd_av_series, _ = get_av_eps(deep_ticker_input)
        dd_data = {
            "earnings_dates": dd_fund["earnings_dates"],
            "income_stmt": dd_fund["income_stmt"],
            "av_eps": dd_av_series,
        }
        eps_series, is_quarterly, source_label = build_eps_series(dd_data)

        fig_dd = make_subplots(
            rows=3, cols=1, shared_xaxes=True, vertical_spacing=0.06,
            row_heights=[0.4, 0.3, 0.3],
            subplot_titles=("Stock Price (USD)", "P/E Ratio (TTM)", "EPS"),
        )

        # Row 1: daily closing price
        dd_dates = dd_hist.index.tz_localize(None) if dd_hist.index.tz else dd_hist.index
        fig_dd.add_trace(
            go.Scatter(x=dd_dates, y=dd_hist["Close"], mode="lines",
                       name="Price", line=dict(color="#1f77b4")),
            row=1, col=1,
        )

        # Rows 2 & 3: P/E (daily price / TTM EPS) and EPS bars
        if eps_series is not None and not eps_series.empty:
            eps_series = eps_series.sort_index()
            ttm_eps = eps_series.rolling(4).sum().dropna() if is_quarterly else eps_series

            pe_dates, pe_vals = [], []
            for trade_date, price in zip(dd_dates, dd_hist["Close"]):
                past = ttm_eps[ttm_eps.index <= trade_date]
                if len(past) > 0 and past.iloc[-1] > 0:
                    pe_dates.append(trade_date)
                    pe_vals.append(price / past.iloc[-1])
            if pe_vals:
                pe_smoothed = pd.Series(pe_vals).rolling(
                    pe_smooth_window(dd_time_range), min_periods=1
                ).mean()
                fig_dd.add_trace(
                    go.Scatter(x=pe_dates, y=pe_smoothed, mode="lines",
                               name="P/E", line=dict(color="#ff7f0e")),
                    row=2, col=1,
                )

            eps_windowed = eps_series[(eps_series.index >= dd_start_date) & (eps_series.index <= dd_end_date)]
            dd_vals = eps_windowed.values
            dd_labels = [""]
            for i in range(1, len(dd_vals)):
                prev, curr = dd_vals[i - 1], dd_vals[i]
                if prev == 0:
                    dd_labels.append("N/A")
                elif prev < 0 and curr < 0:
                    dd_labels.append(f"{(abs(prev) - abs(curr)) / abs(prev) * 100:+.1f}%")
                elif prev < 0 and curr >= 0:
                    dd_labels.append("Turned +")
                elif prev > 0 and curr < 0:
                    dd_labels.append("Turned -")
                else:
                    dd_labels.append(f"{(curr / prev - 1) * 100:+.1f}%")
            fig_dd.add_trace(
                go.Bar(x=eps_windowed.index, y=eps_windowed.values,
                       name="EPS", marker_color="#2ca02c",
                       text=dd_labels, textposition="outside", cliponaxis=False),
                row=3, col=1,
            )

            # Trailing 12-month (4-quarter) rolling average over the quarterly EPS
            # bars. Computed on the full series so the line has proper trailing
            # context at the window's left edge, then sliced to the display window.
            if is_quarterly:
                eps_roll = eps_series.rolling(4).mean()
                eps_roll = eps_roll[
                    (eps_roll.index >= dd_start_date) & (eps_roll.index <= dd_end_date)
                ].dropna()
                if not eps_roll.empty:
                    fig_dd.add_trace(
                        go.Scatter(x=eps_roll.index, y=eps_roll.values,
                                   mode="lines",
                                   name="12-mo avg EPS",
                                   line=dict(color="#d62728", width=2.5),
                                   cliponaxis=False),
                        row=3, col=1,
                    )
                    # Period-over-period growth of the 12-month average itself,
                    # placed in a row just below the zero baseline so the labels
                    # stay clear of the bars and the line (first point blank).
                    roll_growth = growth_labels(list(eps_roll.values))
                    label_y = -0.12 * float(max(eps_windowed.max(), eps_roll.max()))
                    fig_dd.add_trace(
                        go.Scatter(x=eps_roll.index, y=[label_y] * len(eps_roll),
                                   mode="text", text=roll_growth,
                                   textposition="middle center",
                                   textfont=dict(color="#d62728", size=9),
                                   showlegend=False, hoverinfo="skip",
                                   cliponaxis=False),
                        row=3, col=1,
                    )

        fig_dd.update_layout(
            height=750,
            template="plotly_white",
            hovermode="x unified",
            showlegend=False,
            margin=dict(t=40),
        )
        # Lock every panel's x-axis to this section's own selected window.
        fig_dd.update_xaxes(range=dd_x_range, type="date")
        fig_dd.update_xaxes(title_text="Date", row=3, col=1)
        st.plotly_chart(fig_dd, use_container_width=True)
        if eps_series is not None and not eps_series.empty and is_quarterly:
            st.caption(
                "The red line on the EPS panel is the trailing 12-month "
                "(4-quarter) rolling average; red labels show its "
                "period-over-period growth rate."
            )
        st.caption(
            f"{ticker_label(deep_ticker_input, dd_info)} — EPS source: {source_label} · "
            f"P/E smoothed with a {pe_smooth_window(dd_time_range)}-trading-day rolling average."
        )
    else:
        st.warning(
            f"No price data for {deep_ticker_input} — possibly a temporary rate "
            "limit or an unrecognized ticker. Try again shortly."
        )

st.divider()
st.caption(
    "**Data sources:** "
    "Price history — Twelve Data (yfinance fallback) · "
    "Quarterly EPS — Alpha Vantage · "
    "Fundamentals (income statement, balance sheet, ratios) — Yahoo Finance via yfinance, "
    "with Alpha Vantage (OVERVIEW) fallback for the Key Fundamentals table · "
    "Company search — Yahoo Finance · "
    "US inflation (CPI/PCE) — FRED (Federal Reserve Bank of St. Louis). "
    "Metrics may be delayed or unavailable for some tickers."
)

# Fill the API-usage indicator now that all Alpha Vantage calls for this run
# have happened. This is an estimate based on calls THIS app made today (UTC);
# Alpha Vantage doesn't expose true remaining quota, and the counter resets on
# app restart/redeploy.
_av_used = get_av_calls_used()
_av_left = max(0, AV_DAILY_LIMIT - _av_used)
av_usage_placeholder.caption(
    f"Alpha Vantage free API calls today (est.): {_av_used} / {AV_DAILY_LIMIT} used · {_av_left} left"
)


# --- US Inflation heatmaps (CPI / PCE), sourced from FRED ---
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

# All seasonally adjusted (matches the headline figures BLS/BEA report; month-
# over-month inflation is conventionally reported seasonally adjusted too).
INFLATION_SERIES = [
    ("CPI", "CPIAUCSL"),
    ("CPI ex Energy & Food", "CPILFESL"),
    ("PCE", "PCEPI"),
    ("PCE ex Energy & Food", "PCEPILFE"),
]


@st.cache_data(ttl=21600)  # 6h; FRED indices update monthly
def fetch_fred_index(series_id):
    """Fetch a monthly FRED index via its no-API-key CSV endpoint, reindexed to a
    complete monthly calendar so period-over-period math aligns by actual month
    (a positional shift would skew every value after a missing month). Returns a
    Series indexed by month-start date, or None on error. Cached once per series
    so the YoY and MoM tables share a single fetch."""
    try:
        resp = requests.get(
            "https://fred.stlouisfed.org/graph/fredgraph.csv",
            params={"id": series_id}, timeout=20,
        )
        resp.raise_for_status()
        df = pd.read_csv(io.StringIO(resp.text))
        df.columns = ["date", "val"]
        df["date"] = pd.to_datetime(df["date"], errors="coerce")
        df["val"] = pd.to_numeric(df["val"], errors="coerce")
        s = df.dropna().set_index("date")["val"].sort_index()
        if s.empty:
            return None
        return s.reindex(pd.date_range(s.index.min(), s.index.max(), freq="MS"))
    except Exception:
        return None


def period_change(index_series, periods):
    """Percent change over `periods` months (12 = year-over-year, 1 = month-over-
    month), aligned by calendar month. Returns a Series, or None."""
    if index_series is None:
        return None
    return (index_series / index_series.shift(periods) - 1) * 100


def change_grid(change_series, start_year=2010):
    """Pivot a monthly %-change series into {year: [Jan..Dec]} of rounded values."""
    grid = {}
    for date, val in change_series.dropna().items():
        if date.year < start_year:
            continue
        grid.setdefault(date.year, [None] * 12)[date.month - 1] = round(float(val), 1)
    return grid


def _heat_bg(v, vmax):
    """Red heatmap shade scaled to the table's max; near-zero/negative stays white."""
    if v is None or v <= 0 or vmax <= 0:
        return ""
    alpha = min(v / vmax, 1.0) * 0.75
    return f"background-color:rgba(211,47,47,{alpha:.3f});"


def render_inflation_table(title, grid):
    years = sorted(grid.keys(), reverse=True)
    positives = [v for row in grid.values() for v in row if v is not None and v > 0]
    vmax = max(positives) if positives else 1.0
    html = ['<div style="overflow-x:auto; margin-bottom:1.4rem;">']
    html.append(f'<div style="text-align:center; font-weight:700; margin-bottom:4px;">{title}</div>')
    html.append('<table style="border-collapse:collapse; width:100%; font-size:0.8rem; text-align:center;">')
    html.append('<tr><th style="padding:4px 6px; border-bottom:1px solid #ccc;"></th>'
                + ''.join(f'<th style="padding:4px 6px; border-bottom:1px solid #ccc;">{m}</th>' for m in MONTHS)
                + '</tr>')
    for y in years:
        cells = [f'<th style="padding:4px 6px; text-align:right; font-weight:700;">{y}</th>']
        for v in grid[y]:
            if v is None:
                cells.append('<td style="padding:4px 6px;"></td>')
            else:
                cells.append(f'<td style="padding:4px 6px; {_heat_bg(v, vmax)} color:#222;">{v:.1f}</td>')
        html.append('<tr>' + ''.join(cells) + '</tr>')
    html.append('</table></div>')
    st.markdown(''.join(html), unsafe_allow_html=True)


def render_inflation_section(header, caption, periods, label_prefix):
    """Render the four inflation heatmaps for one change type (YoY or MoM)."""
    st.divider()
    st.header(header)
    st.caption(caption)
    for _name, _sid in INFLATION_SERIES:
        change = period_change(fetch_fred_index(_sid), periods)
        if change is None:
            st.caption(f"{_name}: could not load from FRED right now — try Refresh.")
            continue
        render_inflation_table(f"{label_prefix} ({_name})", change_grid(change))


render_inflation_section(
    "US Inflation — Year over Year (%)",
    "Monthly year-over-year change in each price index (seasonally adjusted), from "
    "FRED. Updates automatically as new data is released; blank cells aren't out yet.",
    12, "Year over Year",
)
render_inflation_section(
    "US Inflation — Month over Month (%)",
    "Change from the prior month in each price index (seasonally adjusted), from "
    "FRED. Updates automatically as new data is released; blank cells aren't out yet.",
    1, "Month over Month",
)
