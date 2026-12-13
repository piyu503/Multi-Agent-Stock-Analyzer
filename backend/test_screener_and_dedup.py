"""Unit tests for Screener.in parsing, metric wiring, and finding deduplication."""

from bs4 import BeautifulSoup
from data_providers.screener_provider import (
    _parse_financial_table,
    _parse_growth_tables,
    _parse_peers_html,
    _parse_top_ratios,
)
from agents.metrics import calculate_financial_metrics
from agents.orchestrator import _deduplicate_findings


SAMPLE_SCREENER_HTML = """
<div id="company-info" data-company-id="1234"></div>
<ul id="top-ratios">
  <li><span class="name">Market Cap</span><span class="nowrap value">₹ <span class="number">14,50,000</span> Cr.</span></li>
  <li><span class="name">Current Price</span><span class="nowrap value">₹ <span class="number">3,950</span></span></li>
  <li><span class="name">High / Low</span><span class="nowrap value">₹ <span class="number">4,250</span> / <span class="number">3,300</span></span></li>
  <li><span class="name">Stock P/E</span><span class="nowrap value"><span class="number">28.4</span></span></li>
  <li><span class="name">Book Value</span><span class="nowrap value">₹ <span class="number">260</span></span></li>
  <li><span class="name">Dividend Yield</span><span class="nowrap value"><span class="number">1.45</span> %</span></li>
  <li><span class="name">ROCE</span><span class="nowrap value"><span class="number">64.3</span> %</span></li>
  <li><span class="name">ROE</span><span class="nowrap value"><span class="number">51.2</span> %</span></li>
</ul>
<section id="profit-loss">
  <table class="data-table">
    <thead><tr><th></th><th>Mar 2023</th><th>Mar 2024</th><th>TTM</th></tr></thead>
    <tbody>
      <tr><td>Sales +</td><td>225,458</td><td>240,893</td><td>245,000</td></tr>
      <tr><td>Operating Profit</td><td>59,259</td><td>64,296</td><td>65,000</td></tr>
      <tr><td>Interest</td><td>779</td><td>778</td><td>780</td></tr>
      <tr><td>Depreciation</td><td>5,022</td><td>4,985</td><td>5,000</td></tr>
      <tr><td>Net Profit +</td><td>42,303</td><td>46,099</td><td>47,000</td></tr>
    </tbody>
  </table>
</section>
<section id="balance-sheet">
  <table class="data-table">
    <thead><tr><th></th><th>Mar 2023</th><th>Mar 2024</th></tr></thead>
    <tbody>
      <tr><td>Equity Capital</td><td>366</td><td>362</td></tr>
      <tr><td>Reserves</td><td>90,058</td><td>90,127</td></tr>
      <tr><td>Borrowings +</td><td>7,688</td><td>8,021</td></tr>
    </tbody>
  </table>
</section>
<table class="ranges-table">
  <thead><tr><th colspan="2">Compounded Sales Growth</th></tr></thead>
  <tbody><tr><td>3 Years:</td><td>14%</td></tr></tbody>
</table>
<table class="ranges-table">
  <thead><tr><th colspan="2">Compounded Profit Growth</th></tr></thead>
  <tbody><tr><td>3 Years:</td><td>12%</td></tr></tbody>
</table>
"""

SAMPLE_PEERS_HTML = """
<table class="data-table">
  <thead><tr><th>S.No.</th><th>Name</th><th>CMP Rs.</th><th>P/E</th><th>Mar Cap Rs.Cr.</th><th>ROCE %</th></tr></thead>
  <tbody>
    <tr><td>1.</td><td><a href="/company/TCS/consolidated/">TCS</a></td><td>3950</td><td>28.4</td><td>1450000</td><td>64.3</td></tr>
    <tr><td>2.</td><td><a href="/company/INFY/consolidated/">Infosys</a></td><td>1650</td><td>25.1</td><td>685000</td><td>40.1</td></tr>
    <tr><td>3.</td><td><a href="/company/HCLTECH/consolidated/">HCL Tech</a></td><td>1520</td><td>24.8</td><td>412000</td><td>29.5</td></tr>
  </tbody>
</table>
"""


def test_screener_parsing_and_metrics():
    soup = BeautifulSoup(SAMPLE_SCREENER_HTML, "html.parser")
    ratios = _parse_top_ratios(soup)
    assert ratios["current_price"] == 3950.0
    assert ratios["pe_ratio"] == 28.4
    assert ratios["roce_pct"] == 64.3
    assert ratios["roe_pct"] == 51.2
    assert ratios["pb_ratio"] == round(3950.0 / 260.0, 2)

    pl = _parse_financial_table(soup.select_one("#profit-loss"))
    bs = _parse_financial_table(soup.select_one("#balance-sheet"))
    growth = _parse_growth_tables(soup)
    assert growth["revenue_cagr_3yr_pct"] == 14.0
    assert growth["eps_cagr_3yr_pct"] == 12.0

    # Verify deterministic metric calculation from Screener-extracted fields
    fin = {
        "roce_pct": ratios["roce_pct"],
        "roe_pct": ratios["roe_pct"],
        "total_debt": bs["borrowings"][-1] * 10_000_000.0,
        "total_equity": (bs["equity capital"][-1] + bs["reserves"][-1]) * 10_000_000.0,
        "ebit": pl["operating profit"][-1] * 10_000_000.0,
        "interest_expense": pl["interest"][-1] * 10_000_000.0,
        "revenue": pl["sales"][-1] * 10_000_000.0,
        "pat": pl["net profit"][-1] * 10_000_000.0,
        "eps_cagr_3yr_pct": growth["eps_cagr_3yr_pct"],
    }
    metrics = calculate_financial_metrics(fin, market_data={"pe_ratio": ratios["pe_ratio"]})
    assert metrics["roce_pct"] == 64.3
    assert metrics["roe_pct"] == 51.2
    assert metrics["debt_to_equity"] == round(8021.0 / (362.0 + 90127.0), 2)
    assert metrics["interest_coverage"] == round(64296.0 / 778.0, 2)
    assert metrics["peg_ratio"] is not None

    peers = _parse_peers_html(SAMPLE_PEERS_HTML, "TCS", max_peers=3)
    assert len(peers) == 2
    assert peers[0]["symbol"] == "INFY"
    assert peers[0]["pe"] == 25.1


def test_deduplicate_findings():
    raw = [
        "Complete absence of verified return metrics (ROCE, ROE) and solvency data prevents balance sheet quantification.",
        "Total lack of market pricing, moving averages, and volatility indicators highlights market apathy.",
        "Complete absence of verified return metrics (ROCE, ROE) and solvency data prevents balance sheet quantification.",
        "Rebuttal: Complete absence of verified return metrics ROCE ROE and solvency data prevents quantification.",
        "Input cost inflation in raw materials could compress EBITDA margins by 150 bps.",
    ]
    deduped = _deduplicate_findings(raw)
    assert len(deduped) == 3
    assert "Input cost inflation" in deduped[2]
