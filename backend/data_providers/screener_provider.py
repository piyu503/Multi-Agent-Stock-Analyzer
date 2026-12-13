"""Free Fundamental, Valuation & Peer Data Provider via Screener.in.

Provides verified Indian equity fundamentals (ROCE, ROE, P/E, P/B, D/E,
Interest Coverage inputs, P&L, Balance Sheet, Cash Flow, and Peer Multiples)
for NSE/BSE-listed companies, serving as a reliable primary/fallback source
alongside Dhan API and Yahoo Finance.
"""

import asyncio
import logging
import re
import time
from typing import Any, Dict, List, Optional

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger("equiagentic.data.screener")

_SCREENER_CACHE: Dict[str, Any] = {}
_CACHE_TTL_SEC = 900  # 15 minutes

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def _parse_number(text: Optional[str]) -> Optional[float]:
    """Parse a formatted Indian/Screener numeric string into float."""
    if not text:
        return None
    cleaned = re.sub(r"[,₹%\s]", "", str(text).strip())
    if not cleaned or cleaned in ("-", "--", "N/A", "NA"):
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _parse_top_ratios(soup: BeautifulSoup) -> Dict[str, Any]:
    """Extract top summary ratios from Screener's #top-ratios list."""
    ratios: Dict[str, Any] = {}
    top_ul = soup.select_one("#top-ratios")
    if not top_ul:
        return ratios

    for li in top_ul.select("li"):
        name_el = li.select_one(".name")
        val_el = li.select_one(".value")
        if not name_el or not val_el:
            continue

        label = " ".join(name_el.get_text(" ", strip=True).lower().split())
        nums = [_parse_number(n.get_text(strip=True)) for n in val_el.select(".number")]
        nums = [n for n in nums if n is not None]
        if not nums:
            raw_val = _parse_number(val_el.get_text(strip=True))
            if raw_val is not None:
                nums = [raw_val]

        if not nums:
            continue

        if "market cap" in label:
            ratios["market_cap_cr"] = nums[0]
            ratios["market_cap"] = nums[0] * 10_000_000.0
        elif "current price" in label:
            ratios["current_price"] = nums[0]
        elif "high / low" in label:
            if len(nums) >= 2:
                ratios["year_high"] = nums[0]
                ratios["year_low"] = nums[1]
        elif "stock p/e" in label:
            ratios["pe_ratio"] = nums[0]
        elif "book value" in label:
            ratios["book_value"] = nums[0]
        elif "dividend yield" in label:
            ratios["dividend_yield_pct"] = nums[0]
        elif "roce" in label:
            ratios["roce_pct"] = nums[0]
        elif "roe" in label:
            ratios["roe_pct"] = nums[0]

    cmp_price = ratios.get("current_price")
    book_val = ratios.get("book_value")
    if cmp_price and book_val and book_val > 0:
        ratios["pb_ratio"] = round(cmp_price / book_val, 2)

    return ratios


def _parse_financial_table(section: Optional[Any]) -> Dict[str, List[Optional[float]]]:
    """Parse a Screener financial table (#profit-loss, #balance-sheet, #cash-flow)."""
    if not section:
        return {}
    table = section.select_one("table.data-table")
    if not table:
        return {}

    headers = [th.get_text(" ", strip=True) for th in table.select("thead th")]
    # Skip trailing 'TTM' column when aligning annual balance sheet / P&L snapshots
    ttm_indices = {i for i, h in enumerate(headers) if h.upper() == "TTM"}

    rows: Dict[str, List[Optional[float]]] = {}
    for tr in table.select("tbody tr"):
        cells = tr.select("td")
        if not cells:
            continue
        row_name = re.sub(r"[+\-\xa0]+$", "", cells[0].get_text(" ", strip=True)).strip().lower()
        if not row_name:
            continue

        values: List[Optional[float]] = []
        for idx, td in enumerate(cells[1:], start=1):
            if idx in ttm_indices:
                continue
            values.append(_parse_number(td.get_text(strip=True)))
        rows[row_name] = values

    return rows


def _latest_value(rows: Dict[str, List[Optional[float]]], candidate_keys: List[str]) -> Optional[float]:
    """Return the most recent non-None value from the first matching row key."""
    for key in candidate_keys:
        for row_name, vals in rows.items():
            if row_name == key or row_name.startswith(key):
                for val in reversed(vals):
                    if val is not None:
                        return val
    return None


def _parse_growth_tables(soup: BeautifulSoup) -> Dict[str, float]:
    """Extract 3-Year Compounded Sales & Profit Growth from Screener ranges tables."""
    growth: Dict[str, float] = {}
    for table in soup.select("table.ranges-table"):
        header_el = table.select_one("th")
        if not header_el:
            continue
        title = header_el.get_text(" ", strip=True).lower()
        for tr in table.select("tr"):
            tds = tr.select("td")
            if len(tds) < 2:
                continue
            period = tds[0].get_text(" ", strip=True).lower()
            val = _parse_number(tds[1].get_text(strip=True))
            if val is None:
                continue
            if "3 years" in period:
                if "compounded sales growth" in title:
                    growth["revenue_cagr_3yr_pct"] = val
                elif "compounded profit growth" in title:
                    growth["eps_cagr_3yr_pct"] = val
    return growth


def _parse_peers_html(html_text: str, current_symbol: str, max_peers: int = 4) -> List[Dict[str, Any]]:
    """Parse Screener's peer comparison HTML table into structured peer dicts."""
    soup = BeautifulSoup(html_text, "html.parser")
    peers_section = soup.select_one("#peers")
    table = (peers_section.select_one("table.data-table") if peers_section else None) or soup.select_one("table.data-table")
    if not table:
        return []

    headers = [th.get_text(" ", strip=True).lower() for th in table.select("thead th")]
    col_idx: Dict[str, int] = {}
    for idx, h in enumerate(headers):
        if "name" in h:
            col_idx["name"] = idx
        elif "cmp" in h:
            col_idx["cmp"] = idx
        elif "p/e" in h:
            col_idx["pe"] = idx
        elif "mar cap" in h:
            col_idx["mcap"] = idx
        elif "roce" in h:
            col_idx["roce"] = idx
        elif "div yld" in h:
            col_idx["div_yld"] = idx

    peers: List[Dict[str, Any]] = []
    target_clean = current_symbol.strip().upper()

    for tr in table.select("tbody tr"):
        tds = tr.select("td")
        if not tds:
            continue

        # Locate company link anywhere in the row (column 0, 1, or named column)
        name_td = tds[col_idx["name"]] if "name" in col_idx and col_idx["name"] < len(tds) else tds[0]
        link = name_td.select_one("a[href*='/company/']") or tr.select_one("a[href*='/company/']")
        if not link:
            continue

        href = link.get("href", "")
        parts = [p for p in href.split("/") if p]
        sym = parts[1].upper() if len(parts) >= 2 and parts[0] == "company" else ""
        if not sym or sym == target_clean:
            continue

        # Prefer explicit link text when name column is present; otherwise use first cell short label
        if "name" in col_idx:
            company_name = link.get_text(" ", strip=True) or sym
        else:
            strong_el = tds[0].select_one("a, strong, b, span")
            company_name = (strong_el.get_text(" ", strip=True) if strong_el else tds[0].get_text(" ", strip=True).split("\n")[0][:60]) or sym

        pe_val = _parse_number(tds[col_idx["pe"]].get_text(strip=True)) if "pe" in col_idx and col_idx["pe"] < len(tds) else None
        mcap_val = _parse_number(tds[col_idx["mcap"]].get_text(strip=True)) if "mcap" in col_idx and col_idx["mcap"] < len(tds) else None
        roce_val = _parse_number(tds[col_idx["roce"]].get_text(strip=True)) if "roce" in col_idx and col_idx["roce"] < len(tds) else None
        cmp_val = _parse_number(tds[col_idx["cmp"]].get_text(strip=True)) if "cmp" in col_idx and col_idx["cmp"] < len(tds) else None

        peers.append({
            "symbol": sym,
            "company_name": company_name,
            "exchange": "NSE",
            "pe": round(pe_val, 2) if pe_val is not None else None,
            "pb": None,
            "market_cap_cr": round(mcap_val, 1) if mcap_val is not None else None,
            "roce_pct": round(roce_val, 2) if roce_val is not None else None,
            "cmp": round(cmp_val, 2) if cmp_val is not None else None,
            "source": "Screener.in",
        })
        if len(peers) >= max_peers:
            break

    return peers


async def fetch_screener_data(symbol: str) -> Dict[str, Any]:
    """Fetch fundamentals, valuation ratios, and peers from Screener.in."""
    clean_sym = symbol.strip().upper()
    if not clean_sym:
        return {"status": "unavailable", "financials": {}, "peers": []}

    now = time.time()
    cached = _SCREENER_CACHE.get(clean_sym)
    if cached and (now - cached["ts"]) < _CACHE_TTL_SEC:
        return cached["data"]

    urls = [
        f"https://www.screener.in/company/{clean_sym}/consolidated/",
        f"https://www.screener.in/company/{clean_sym}/",
    ]

    html_text: Optional[str] = None
    async with httpx.AsyncClient(headers=_HEADERS, timeout=8.0, follow_redirects=True) as client:
        for url in urls:
            try:
                resp = await client.get(url)
                if resp.status_code == 200 and "top-ratios" in resp.text:
                    soup_probe = BeautifulSoup(resp.text, "html.parser")
                    ratios_probe = _parse_top_ratios(soup_probe)
                    if ratios_probe.get("current_price") or ratios_probe.get("market_cap"):
                        html_text = resp.text
                        break
            except Exception as exc:
                logger.debug(f"Screener fetch failed for {url}: {exc}")

        if not html_text:
            result = {"source": "Screener.in", "status": "unavailable", "financials": {}, "peers": []}
            _SCREENER_CACHE[clean_sym] = {"ts": now, "data": result}
            return result

        soup = BeautifulSoup(html_text, "html.parser")
        ratios = _parse_top_ratios(soup)
        pl_rows = _parse_financial_table(soup.select_one("#profit-loss"))
        bs_rows = _parse_financial_table(soup.select_one("#balance-sheet"))
        cf_rows = _parse_financial_table(soup.select_one("#cash-flow"))
        growth = _parse_growth_tables(soup)

        # Convert Screener Cr. figures into INR to stay unit-consistent with yfinance_provider
        cr_to_inr = 10_000_000.0
        rev_cr = _latest_value(pl_rows, ["sales", "revenue", "interest earned"])
        ebit_cr = _latest_value(pl_rows, ["operating profit", "financing profit"])
        interest_cr = _latest_value(pl_rows, ["interest"])
        depreciation_cr = _latest_value(pl_rows, ["depreciation"])
        pat_cr = _latest_value(pl_rows, ["net profit"])

        eq_cap_cr = _latest_value(bs_rows, ["equity capital", "share capital"])
        reserves_cr = _latest_value(bs_rows, ["reserves"])
        debt_cr = _latest_value(bs_rows, ["borrowings"])
        cfo_cr = _latest_value(cf_rows, ["cash from operating activity"])

        fin_dict: Dict[str, Any] = {}
        if rev_cr is not None:
            fin_dict["revenue"] = rev_cr * cr_to_inr
        if ebit_cr is not None:
            fin_dict["ebit"] = ebit_cr * cr_to_inr
            if depreciation_cr is not None:
                fin_dict["ebitda"] = (ebit_cr + depreciation_cr) * cr_to_inr
            else:
                fin_dict["ebitda"] = ebit_cr * cr_to_inr
        if interest_cr is not None:
            fin_dict["interest_expense"] = abs(interest_cr) * cr_to_inr
        if pat_cr is not None:
            fin_dict["pat"] = pat_cr * cr_to_inr
        if eq_cap_cr is not None or reserves_cr is not None:
            fin_dict["total_equity"] = ((eq_cap_cr or 0.0) + (reserves_cr or 0.0)) * cr_to_inr
        if debt_cr is not None:
            fin_dict["total_debt"] = debt_cr * cr_to_inr
        if cfo_cr is not None:
            fin_dict["cfo"] = cfo_cr * cr_to_inr

        for key in ("roce_pct", "roe_pct", "pe_ratio"):
            if ratios.get(key) is not None:
                fin_dict[key] = ratios[key]
        fin_dict.update(growth)

        # Compute EV/EBITDA fallback if market_cap, debt, and ebitda are available
        ev_ebitda = None
        if ratios.get("market_cap") and fin_dict.get("ebitda") and fin_dict["ebitda"] > 0:
            ev = ratios["market_cap"] + fin_dict.get("total_debt", 0.0)
            ev_ebitda = round(ev / fin_dict["ebitda"], 2)

        # Parse Screener peers directly from #peers section in the fetched HTML
        peers: List[Dict[str, Any]] = _parse_peers_html(html_text, clean_sym, max_peers=4)
        if not peers:
            comp_info = soup.select_one("#company-info[data-company-id]")
            if comp_info:
                comp_id = comp_info.get("data-company-id")
                if comp_id:
                    try:
                        peers_resp = await client.get(f"https://www.screener.in/api/company/{comp_id}/peers/")
                        if peers_resp.status_code == 200:
                            peers = _parse_peers_html(peers_resp.text, clean_sym, max_peers=4)
                    except Exception as exc:
                        logger.debug(f"Screener peers fetch failed for {clean_sym}: {exc}")

        result = {
            "source": "Screener.in",
            "status": "success",
            "current_price": ratios.get("current_price"),
            "market_cap": ratios.get("market_cap"),
            "pe_ratio": ratios.get("pe_ratio"),
            "pb_ratio": ratios.get("pb_ratio"),
            "ev_ebitda": ev_ebitda,
            "dividend_yield_pct": ratios.get("dividend_yield_pct"),
            "year_high": ratios.get("year_high"),
            "year_low": ratios.get("year_low"),
            "roce_pct": ratios.get("roce_pct"),
            "roe_pct": ratios.get("roe_pct"),
            "financials": fin_dict,
            "peers": peers,
        }
        _SCREENER_CACHE[clean_sym] = {"ts": now, "data": result}
        return result
