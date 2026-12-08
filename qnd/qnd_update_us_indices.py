# Run with the following command from the parent company:
# $ python -m qnd.qnd_update_us_indices

import asyncio
import json
import re
import urllib.parse
from datetime import datetime
from time import perf_counter

import bs4
import yfinance as yf

from app.services import crawler_core as crawler_core_service
from app.utils import conv

cache: dict[str, dict] = {}


async def populate_sector_and_market_cap(data_obj: list[dict]) -> list[dict]:
    count = 0
    for row in data_obj:
        try:
            symbol = row.get("symbol") or ""
            if symbol:
                exchange, code = symbol.split(":")
                yf_symbol = code
                info = cache.get(yf_symbol)
                if info is None:
                    try:
                        ticker = yf.Ticker(yf_symbol)
                        info = ticker.info
                        cache[yf_symbol] = info
                        count += 1
                    except Exception as e:
                        print(f"Error fetching data for {yf_symbol}: {e}")
                        print(f"Row data: {row}")
                if info:
                    row["sector"] = info.get("sector", "")
                    row["market_cap"] = info.get("marketCap", 0)
        except Exception as e:
            print(f"Exception occurred while processing row: {row}")
            raise

        if count % 50 == 0 and count > 0:
            print(f"Fetched fresh data for {count} symbols from Yahoo Finance...")

    if count % 50 != 0:
        print(f"Fetched fresh data for {count} symbols from Yahoo Finance...")

    return data_obj


async def update_us_index(index: str, num_check: int):
    url = ""
    table_attr_filter = None
    raw_cell_content = False
    symbol_prefix = ""
    to_file = ""
    columns_to_drop = [
        "#",
        "Price",
        # "Market Cap",
        "Revenue",
        "Net Income",
        "EPS",
        "Volume",
        "GICS Sub-Industry",
        "Headquarters Location",
        "Date added",
        "CIK",
        "Founded",
        "SEC filings",
    ]
    columns_remap = {
        "Symbol": "symbol",
        "Company Name": "company",
        "Sector": "sector",
        "Security": "company",
        "GICS Sector": "sector",
        "Market Cap": "market_cap",
    }
    index = index.upper()
    match index:
        case "NASDAQ100" | "NASDAQ 100" | "NASDAQ-100":
            url = "https://finspry.com/lists/nasdaq100"
            to_file = "resources/indices/nasdaq100.json"
            symbol_prefix = "NASDAQ:"
            raw_cell_content = False
        case "SP500" | "SP 500" | "SP-500" | "S&P500" | "S&P 500" | "S&P-500":
            url = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
            to_file = "resources/indices/sp500.json"
            table_attr_filter = {"id": "constituents"}
            raw_cell_content = True
        case "SP400" | "SP 400" | "SP-400" | "S&P400" | "S&P 400" | "S&P-400":
            url = "https://en.wikipedia.org/wiki/List_of_S%26P_400_companies"
            to_file = "resources/indices/spmidcap400.json"
            table_attr_filter = {"id": "constituents"}
            raw_cell_content = True
        case "SP600" | "SP 600" | "SP-600" | "S&P600" | "S&P 600" | "S&P-600":
            url = "https://en.wikipedia.org/wiki/List_of_S%26P_600_companies"
            to_file = "resources/indices/spsmallcap600.json"
            table_attr_filter = {"id": "constituents"}
            raw_cell_content = True

    data = await crawler_core_service.scrape_data_table(
        url, raw_cell_content=raw_cell_content, table_attr_filter=table_attr_filter
    )
    if data is None or data.empty:
        raise OSError(f"No data available from {url}.")
    if len(data) < num_check:
        raise ValueError(f"Expected at least {num_check} entries, but got {len(data)}.")

    # Base transformations
    for col in columns_to_drop:
        if col in data.columns:
            data = data.drop(columns=[col])
    for old_col, new_col in columns_remap.items():
        if old_col in data.columns:
            data = data.rename(columns={old_col: new_col})

    # Remove display prefixes only from plain-text ticker cells, preserving raw HTML links.
    if not raw_cell_content:
        data["symbol"] = data["symbol"].apply(lambda x: x.split()[-1].strip() if isinstance(x, str) else x)

    # Specific transformation
    # if column "market_cap" exists, convert it to float. Notes:
    # - value of this column usually start with $, and may followed by a space
    # - value of this column may end with a letter, which indicates the unit,
    #   e.g. T for trillion, B for billion, M for million, K for thousand
    if "market_cap" in data.columns:

        def convert_market_cap(value):
            if isinstance(value, str):
                value = value.replace("$", "").replace(",", "").strip()
                if value[-1] in ["T", "B", "M", "K"]:
                    unit = value[-1]
                    value = float(value[:-1])
                    if unit == "T":
                        value *= 1e12
                    elif unit == "B":
                        value *= 1e9
                    elif unit == "M":
                        value *= 1e6
                    elif unit == "K":
                        value *= 1e3
                else:
                    value = float(value)
            return int(value)

        data["market_cap"] = data["market_cap"].apply(convert_market_cap)

    # Specific transformation
    if url.startswith("https://en.wikipedia.org/"):
        data["company"] = data["company"].str.replace(r"<[^>]+>", "", regex=True).str.strip()
        exchange_domains = {"nyse.com": "NYSE", "nasdaq.com": "NASDAQ", "cboe.com": "CBOE"}
        symbols = []
        for company, raw_cell in data[["company", "symbol"]].itertuples(index=False, name=None):
            if not isinstance(raw_cell, str):
                raise ValueError(f"Invalid symbol cell for {company!r}: {raw_cell!r}")
            cell = bs4.BeautifulSoup(raw_cell, "html.parser")
            for citation in cell.find_all("sup"):
                citation.decompose()

            exchange = ""
            quote_link = None
            for link in cell.find_all("a", href=True):
                hostname = urllib.parse.urlsplit(link["href"]).hostname or ""
                exchange = next(
                    (
                        code
                        for domain, code in exchange_domains.items()
                        if hostname == domain or hostname.endswith(f".{domain}")
                    ),
                    "",
                )
                if exchange:
                    quote_link = link
                    break

            symbol = (quote_link if quote_link is not None else cell).get_text(strip=True)
            if not re.fullmatch(r"[A-Z][A-Z0-9]*(?:[.-][A-Z0-9]+)*", symbol):
                raise ValueError(f"Invalid stock symbol for {company!r}: {symbol!r}")
            symbols.append(f"{exchange or 'ERROR'}:{symbol}")
        data["symbol"] = symbols

    if symbol_prefix:
        data["symbol"] = data["symbol"].apply(lambda x: symbol_prefix + x.strip())

    timestamp = datetime.now().strftime("%Y-%m-%d")
    data_obj = data.to_dict(orient="records")
    if url.startswith("https://en.wikipedia.org/"):
        start = perf_counter()
        data_obj = await populate_sector_and_market_cap(data_obj)
        end = perf_counter()
        print(f"populate_sector_and_market_cap took {end - start:.2f} seconds")
    final_obj = {
        "date": timestamp,
        "data": data_obj,
    }
    with open(to_file, "w") as f:
        json.dump(final_obj, f, indent=4)
    print(f"{index} data with {len(data)} rows has been updated and saved to {to_file}.")

    if url.startswith("https://en.wikipedia.org/"):
        print(f"Fetched {len(data)} rows from {url}.")
        # print(data.to_string(index=False))
        return


async def main():
    await update_us_index("NASDAQ100", 90)
    await update_us_index("SP500", 490)
    await update_us_index("SP400", 380)
    await update_us_index("SP600", 550)


asyncio.run(main())
