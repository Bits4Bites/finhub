# FinHub API Documentation

Base URL: `http://localhost:8000`

## Ticker and symbol inputs

Ticker and symbol lookup inputs accept **Yahoo Finance** format (e.g. `CBA.AX`) or
**`EXCHANGE:CODE`** format (e.g. `NASDAQ:AAPL`). A bare `CODE`, such as `AAPL`, defaults to a
**US stock symbol**. Use an exchange prefix or Yahoo Finance market suffix for non-US stocks.

## Response format

API results are normally returned with **HTTP 200** in a JSON envelope containing `status` and
`message`. Clients must examine **both fields** for the detailed application result; HTTP 200 alone
does not indicate application success. When an endpoint returns a result payload, it is wrapped in
the envelope's optional `data` field:

```json
{
  "status": 200,
  "message": "ok",
  "data": {}
}
```

`extra` contains optional endpoint-specific metadata, including background-task state. Unavailable
optional fields may be omitted; an empty object or list is still a valid `data` payload.

Asynchronous operations can return HTTP `202` while running. Authentication errors, invalid requests,
unavailable results, and unexpected errors can use non-200 HTTP statuses. Some validation errors use
a `detail` body. `GET /market/index/{index_id}` returns index JSON directly, without the envelope.
Redirects use HTTP `307`.

Each `start_*_async` endpoint returns an opaque task ID. Poll the matching `poll_*_async` endpoint
with that ID to retrieve task state and results. An equivalent request may reuse an existing task.
Task state and results expire after one hour. Unknown or unavailable task IDs return HTTP `404`;
submit a new start request when a task is no longer available.

Market data and analyses are snapshots; use response timestamps to assess their freshness.

---

## Authentication

All endpoints under `/stocks`, `/events`, `/ai`, and `/toz` are protected by an API key. The
root (`/`), health (`/health`), application-info (`/info`), and market (`/market`) endpoints are
open.

When API-key authentication is enabled for the deployment, clients must send their key in the
case-insensitive `X-API-Key` request header. Obtain credentials from the service operator.
A missing or incorrect key returns `401`:

```json
{
  "status": 401,
  "message": "Invalid or missing API key"
}
```

**Example:**

```bash
curl -H 'X-API-Key: your-api-key' 'http://localhost:8000/stocks/quotes?symbols=AAPL'
```

---

## Node Chaining

Event and AI task requests may return HTTP `307` with a `Location` header. Follow the redirect while
preserving the request method, body, and required authentication header.

Forwarded requests have a default 600-second response timeout. Clients may override it with
`X-FinHub-Forward-Timeout-Seconds`, which must be finite, greater than zero, and no more than 86400 seconds.
Invalid values return HTTP `422`. An unavailable result or request timeout can return HTTP `502`.

---

## Market

### `GET /market/index/{country}-{index}/quote`

Get the latest available index quote. This is a draft endpoint with Vietnamese index coverage only.

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `country` | path | Yes | Country label, such as `VN`. Country-specific matching is not enforced in this draft. |
| `index` | path | Yes | `VN30`, `VN100`, `VNINDEX`, `HNX30`, `HNX`, or `UPCOM`. Matching ignores case and surrounding whitespace. Other markets are not supported. |

The result in `data` is a single quote object, not a symbol-keyed dictionary.
It contains `market_price`, `market_open`, `market_day_high`,
`market_day_low`, and `market_volume`. Price values are **index points**, not currency amounts;
`currency` is omitted. Before a final close is available, the latest level may use an available opening value.
Unsupported indexes and unavailable quotes return application status `404` with `data` omitted.

Observation timestamps, price changes, percentage changes, and 52-week ranges are not returned in this draft.

```bash
curl 'http://localhost:8000/market/index/VN-VN30/quote'
```

### `GET /market/index/{country}-{index}/members`

Get the member company profiles for a market index. No API key is required.

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `country` | path | Yes | Country label, such as `AU`, `US`, or `VN`. The index identifier selects membership; this label does not filter results. |
| `index` | path | Yes | Case-insensitive index identifier; surrounding whitespace is ignored. Supported values include `ASX20`, `ASX50`, `ASX100`, `ASX200`, `ASX300`, `HNX30`, `NASDAQ100`, `SP400`, `SP500`, `SP600`, `VN30`, and `VN100`. |

The result in `data` is a list of member profiles in published order, not a dictionary keyed by ticker.

| Member field | Type | Meaning |
|--------------|------|---------|
| `symbol` | string | Uppercase `EXCHANGE:CODE` identifier, such as `ASX:CBA`, `NASDAQ:AAPL`, or `HOSE:VCB`. |
| `name` | string | Company or issuer name; defaults to the member symbol. |
| `sector` | string | Sector or industry label; defaults to the member symbol. |
| `market_cap` | integer | Market capitalization in the reported market currency, or `0` when unavailable. No currency code is included. |
| `country` | string | The member's country code, such as `AU`, `US`, or `VN`; not a copy of the requested country label. |

Unsupported, unavailable, or empty indexes return application status `404`, message `not found`,
and `data: []`. The snapshot `date` is not included. This is membership data, not live index prices;
membership and capitalization may not reflect real-time changes. Capitalization values are not
converted to a common currency.

**Example:**

```bash
curl 'http://localhost:8000/market/index/US-NASDAQ100/members'
```

Example response with one member shown:

```json
{
  "status": 200,
  "message": "ok",
  "data": [
    {
      "symbol": "NASDAQ:AAPL",
      "name": "Apple Inc.",
      "sector": "Technology",
      "market_cap": 5060000000000,
      "country": "US"
    }
  ]
}
```

### `GET /market/index/{index_id}`

> **Deprecated.** Clients should migrate to `GET /market/index/{country}-{index}/members`,
> for example `/market/index/AU-ASX20/members`. This endpoint remains available for existing clients.

The replacement uses the standard response envelope and member profile fields: `company` becomes
`name`, and the snapshot `date` is not included. Empty or unavailable membership is reported with
application status `404` and `data: []`; clients must inspect the envelope's `status` rather than
rely on HTTP `404` for unavailable membership.

Get a market-index constituent snapshot. No API key is required. The index ID is case-insensitive
and must be one of the supported values.

| Parameter  | Type | Required | Description                                                                                                                             |
|------------|------|----------|-----------------------------------------------------------------------------------------------------------------------------------------|
| `index_id` | path | Yes      | Supported values: `ASX20`, `ASX50`, `ASX100`, `ASX200`, `ASX300`, `NASDAQ100`, `SP500`, `SP400`, `SP600`, `HNX30`, `VN30`, and `VN100`. |

**Response:** An `application/json` snapshot object, returned directly without a FinHub
response envelope or `status`/`message` fields.

| Field | Type | Meaning |
|-------|------|---------|
| `date` | string | Snapshot date in `YYYY-MM-DD` form, not a live quote timestamp. |
| `data` | array of objects | Constituents in published order, not a dictionary keyed by ticker. Empty snapshots contain `[]`. |
| `data[].symbol` | string | Published uppercase `EXCHANGE:CODE` identifier, such as `ASX:CBA`, `NASDAQ:AAPL`, or `HOSE:VIC`. |
| `data[].company` | string | Company or issuer name. |
| `data[].sector` | string, optional | Sector or industry label, when published. |
| `data[].market_cap` | integer, optional | Market capitalization in the reported market currency, when published. No currency code is included. |

Optional fields vary by index and snapshot: records may include `sector`, `market_cap`, or both.
Fields that are not published are omitted, not filled with default values. Capitalization values
are not converted to a common currency.
This is constituent membership data, not index prices or performance.

**Example:**

```bash
curl 'http://localhost:8000/market/index/SP500'
```

```json
{
  "date": "2026-07-28",
  "data": [
    {
      "symbol": "NASDAQ:AAPL",
      "company": "Apple Inc.",
      "sector": "Information Technology"
    }
  ]
}
```

> Constituents may not reflect real-time changes. Unsupported or unavailable IDs return HTTP `404`.

---

## Stocks

### `GET /stocks/quotes`

Get stock quotes for multiple symbols.

| Parameter | Type  | Required | Description                                                                                                               |
|-----------|-------|----------|---------------------------------------------------------------------------------------------------------------------------|
| `symbols` | query | Yes      | Comma-separated Yahoo Finance (`CBA.AX`) or `EXCHANGE:CODE` (`NASDAQ:AAPL`) symbols. Bare codes such as `AAPL` default to US stocks. |

**Example:**

```bash
curl 'http://localhost:8000/stocks/quotes?symbols=AAPL,NASDAQ:MSFT'
```

The returned `data` is a dictionary of quotes keyed by the requested symbols, trimmed and **always uppercase**.
Key notation is otherwise preserved **as-is**, rather than converted to a single `CODE` or `EXCHANGE:CODE` format:
`aapl` returns key `AAPL`, `nasdaq:aapl` returns `NASDAQ:AAPL`, and Yahoo Finance symbols such as `cba.ax` and
`vcb.vn` return `CBA.AX` and `VCB.VN`. Bare codes do not gain an exchange prefix, and market suffixes are retained.
Unavailable symbols are omitted; no matching quotes produce an empty dictionary.

---

### `GET /stocks/{symbol}/overview`

Get overview information for a ticker symbol.

| Parameter | Type | Required | Description                                                              |
|-----------|------|----------|--------------------------------------------------------------------------|
| `symbol`  | path | Yes      | Yahoo Finance (`CBA.AX`) or `EXCHANGE:CODE` (`NASDAQ:AAPL`) symbol. A bare code such as `AAPL` defaults to a US stock. |

**Example:**

```bash
curl 'http://localhost:8000/stocks/AAPL/overview'
```

---

### `GET /stocks/{symbol}/info`

Get detailed information for a ticker symbol.

| Parameter | Type | Required | Description                                                              |
|-----------|------|----------|--------------------------------------------------------------------------|
| `symbol`  | path | Yes      | Yahoo Finance (`CBA.AX`) or `EXCHANGE:CODE` (`NASDAQ:AAPL`) symbol. A bare code such as `AAPL` defaults to a US stock. |

**Example:**

```bash
curl 'http://localhost:8000/stocks/AAPL/info'
```

---

### `GET /stocks/{symbol}/history`

Get historical daily price data for a ticker symbol.

| Parameter | Type  | Required | Default | Description                                                              |
|-----------|-------|----------|---------|--------------------------------------------------------------------------|
| `symbol`  | path  | Yes      |         | Yahoo Finance (`CBA.AX`) or `EXCHANGE:CODE` (`NASDAQ:AAPL`) symbol. A bare code such as `AAPL` defaults to a US stock. |
| `days`    | query | No       | `100`   | Number of days of historical data to retrieve.                           |

**Example:**

```bash
curl 'http://localhost:8000/stocks/AAPL/history?days=30'
```

---

### `GET /stocks/{symbol}/quote_at/{date_str}`

Get stock quote at a specific date.

| Parameter  | Type | Required | Description                                   |
|------------|------|----------|-----------------------------------------------|
| `symbol`   | path | Yes      | Yahoo Finance (`CBA.AX`) or `EXCHANGE:CODE` (`NASDAQ:AAPL`) symbol. A bare code such as `AAPL` defaults to a US stock. |
| `date_str` | path | Yes      | Date in `YYYY-MM-DD` format.                  |

> If the date falls on a non-trading day, the API may return the most recent quote on or before that date within the
> preceding 14 calendar days. If no eligible quote exists in that inclusive window, the result has status `404`
> and no `data`.

**Example:**

```bash
curl 'http://localhost:8000/stocks/AAPL/quote_at/2026-04-01'
```

---

### `GET /stocks/index/{index}/companies`

> **Deprecated.** Clients should migrate to `GET /market/index/{country}-{index}/members`,
> for example `/market/index/US-NASDAQ100/members`. This endpoint remains available for existing clients.

The replacement retains the member profile fields but reports unsupported, unavailable, or empty
indexes with application status `404` and `data: []`, instead of this endpoint's application status `200`.

Get list of companies for a given market index.

| Parameter | Type | Required | Description                                                                                                                              |
|-----------|------|----------|------------------------------------------------------------------------------------------------------------------------------------------|
| `index`   | path | Yes      | Index name. Supported: `ASX20`, `ASX50`, `ASX100`, `ASX200`, `ASX300`, `NASDAQ100`, `SP500`, `SP400`, `SP600`, `VN30`, `VN100`, `HNX30`. |

**Example:**

```bash
curl 'http://localhost:8000/stocks/index/NASDAQ100/companies'
```

> The data may not be up-to-date as the API relies on static data files for index constituents.

---

## Events

### `GET /events/upcoming_dividends`

Get upcoming dividend/distribution events for a market.

| Parameter | Type  | Required | Description                                                                                                                        |
|-----------|-------|----------|------------------------------------------------------------------------------------------------------------------------------------|
| `country` | query | Yes      | Country code: `AU`, `US`, or `VN`.                                                                                                 |
| `index`   | query | No       | Filter by index: `ASX20`, `ASX50`, `ASX100`, `ASX200`, `ASX300`, `NASDAQ100`, `SP500`, `SP400`, `SP600`, `VN30`, `VN100`, `HNX30`. |

Events for stocks in major indices (ASX300, NASDAQ100, SP500, SP400, VN100) include AI-generated dividend analysis.

**Example:**

```bash
curl 'http://localhost:8000/events/upcoming_dividends?country=AU&index=ASX200'
```

### `GET /events/start_upcoming_dividends_async` and `GET /events/poll_upcoming_dividends_async`

Run the upcoming-dividends request in the background. Call the start endpoint with the same `country` and `index`
parameters, then call the poll endpoint with the returned task ID. Task state and results expire after one hour.

| Endpoint | Parameter | Type  | Required | Description                                                                                                   |
|----------|-----------|-------|----------|---------------------------------------------------------------------------------------------------------------|
| Start    | `country` | query | No       | Country code used when starting: `AU`, `US`, or `VN`; defaults to an empty string.                            |
| Start    | `index`   | query | No       | Optional stock-index filter used when starting a task; supports the same indices as the synchronous endpoint. |
| Poll     | `task_id` | query | Yes      | Task ID returned by the start endpoint.                                                                       |

```bash
# Start a task
curl 'http://localhost:8000/events/start_upcoming_dividends_async?country=AU&index=ASX200'

# Poll a task
curl 'http://localhost:8000/events/poll_upcoming_dividends_async?task_id=<TASK_ID>'
```

Starting a task returns HTTP `202`:

```json
{
  "status": 202,
  "message": "Task started",
  "extra": {
    "task_id": "opaque-task-id",
    "state": "RUNNING"
  }
}
```

Polling returns:

| HTTP status | Task state  | Result                                              |
|-------------|-------------|-----------------------------------------------------|
| `202`       | `RUNNING`   | The task is still running.                          |
| `200`       | `COMPLETED` | The standard upcoming-dividends payload in `data`.  |
| `500`       | `FAILED`    | The background task failed.                         |
| `404`       | —           | The task ID is unknown or expired.                 |

The current endpoint starts a task even when `country` is omitted or unsupported. That task completes without event
data; polling returns `status=501` and an unsupported-country message.

---

### `GET /events/upcoming_earnings`

Get upcoming earnings events for a market.

Each event includes `market_cap`, `eps`, `eps_forecast`, `revenue`, `revenue_forecast`, and `currency`.
Market capitalization and revenues use whole currency units; EPS values retain fractions and may be negative.
Unavailable financial amounts use zero, so zero does not distinguish missing data from an actual zero.
Currency is `AUD` for Australia and `USD` for the United States. Completed asynchronous requests return the same fields.

| Parameter | Type  | Required | Description                                                                                              |
|-----------|-------|----------|----------------------------------------------------------------------------------------------------------|
| `country` | query | Yes      | Country code: `AU` or `US`.                                                                              |
| `index`   | query | No       | Filter by index: `ASX20`, `ASX50`, `ASX100`, `ASX200`, `ASX300`, `NASDAQ100`, `SP500`, `SP400`, `SP600`. |

**Example:**

```bash
curl 'http://localhost:8000/events/upcoming_earnings?country=US&index=SP500'
```

### `GET /events/start_upcoming_earnings_async` and `GET /events/poll_upcoming_earnings_async`

Run the upcoming-earnings request in the background using the same one-hour task lifecycle as
the upcoming-dividends async endpoints.

| Endpoint | Parameter | Type  | Required | Description                                                                    |
|----------|-----------|-------|----------|--------------------------------------------------------------------------------|
| Start    | `country` | query | No       | Country code used when starting: `AU` or `US`; defaults to an empty string.    |
| Start    | `index`   | query | No       | Optional stock-index filter used when starting a task.                         |
| Poll     | `task_id` | query | Yes      | Task ID returned by the start endpoint.                                        |

```bash
# Start a task
curl 'http://localhost:8000/events/start_upcoming_earnings_async?country=US&index=SP500'

# Poll a task
curl 'http://localhost:8000/events/poll_upcoming_earnings_async?task_id=<TASK_ID>'
```

Starting a task returns HTTP `202`:

```json
{
  "status": 202,
  "message": "Task started",
  "extra": {
    "task_id": "opaque-task-id",
    "state": "RUNNING"
  }
}
```

Polling returns:

| HTTP status | Task state  | Result                                             |
|-------------|-------------|----------------------------------------------------|
| `202`       | `RUNNING`   | The task is still running.                         |
| `200`       | `COMPLETED` | The standard upcoming-earnings payload in `data`.  |
| `500`       | `FAILED`    | The background task failed.                        |
| `404`       | —           | The task ID is unknown or expired.                |

The current endpoint starts a task even when `country` is omitted or unsupported. That task completes without event
data; polling returns `status=501` and an unsupported-country message.

---

### `GET /events/new_listings`

Get all confirmed current or upcoming listing events for a market, ordered by listing date. AI analysis is attempted
for up to five eligible listings.

| Parameter | Type  | Required | Description                                                                  |
|-----------|-------|----------|------------------------------------------------------------------------------|
| `country` | query | No       | Country code; defaults to an empty string. Supports `AU` and `US`.           |

**Example:**

```bash
curl 'http://localhost:8000/events/new_listings?country=AU'
```

Omitting `country` or supplying an unsupported country returns `status=501`, an
unsupported-country message, and no `data`.

For a successful request, `data` is an array of `ListingEvent` objects:

| Field                     | Description                                                             |
|---------------------------|-------------------------------------------------------------------------|
| `symbol`                  | Canonical exchange-qualified listing symbol.                            |
| `exchange`                | Exchange code, when available.                                          |
| `company_name`            | Issuer name, when available.                                            |
| `timestamp`               | Unix timestamp corresponding to the listing date.                       |
| `timestamp_str`           | String representation of the listing timestamp.                         |
| `event_category`          | Event category supplied by the source, when available.                  |
| `source_name`             | Source name, when available.                                            |
| `link`                    | Source URL containing listing details, when available.                  |
| `issue_price`             | Positive fixed offer price or lower bound of an offer-price range.      |
| `issue_price_upper`       | Optional upper bound of an offer-price range; omitted for fixed prices. |
| `currency`                | Currency used for the offer price and capital raise.                    |
| `capital_to_raise`        | Positive whole-unit target capital raise, when available.               |
| `issue_type`              | Security or offer type, when available.                                 |
| `sector` / `industry`     | Issuer sector and industry, when available.                             |
| `principal_activities`    | Summary of the issuer's principal business activities, when available.  |
| `public_offer_close_date` | Public-offer closing date, when applicable.                             |
| `is_underwritten`         | Whether underwriting was disclosed.                                     |
| `underwriters`            | Disclosed underwriting organizations.                                   |
| `lead_managers`           | Disclosed lead managers.                                                |
| `analysis_status`         | `NotStarted`, `Completed`, `Failed`, or `Skipped`.                      |
| `analysis_error`          | Analysis failure detail when `analysis_status=Failed`.                  |
| `analysis`                | Structured `ListingAnalysis` when analysis completes.                   |

An offer-price range of `AUD 0.20-0.25` is returned as `issue_price=0.20` and `issue_price_upper=0.25`.
A fixed price continues to use `issue_price` only.

Analysis is available for up to five eligible listings per request. Listings without analysis remain
in the date-ordered response. Inspect each listing's `analysis_status` and, when present,
`analysis_error` to determine whether analysis completed, failed, or was skipped.

`ListingAnalysis` contains:

| Field                  | Description                                                                                        |
|------------------------|----------------------------------------------------------------------------------------------------|
| `symbol`               | Canonical symbol analyzed.                                                                         |
| `as_of`                | Analysis finalization timestamp.                                                                   |
| `listing_status`       | `Upcoming` or `Listed`.                                                                            |
| `overall_data_quality` | `High`, `Medium`, `Low`, or `Insufficient`.                                                        |
| `executive_summary`    | Evidence-linked summary, assumptions, data gaps, and data quality.                                 |
| `overall_stance`       | `Bullish`, `Neutral`, `Bearish`, or `InsufficientData`.                                            |
| `overall_confidence`   | Confidence score from zero through 100.                                                            |
| `offer`                | Issue-price, capital-raise, underwriting, use-of-funds, dilution, and escrow assessment.           |
| `business`             | Business model, revenue sources, competitive position, and sector context.                         |
| `financials`           | Historical performance, profitability, cash flow, balance sheet, funding, and forecast assessment. |
| `valuation`            | Valuation view, optional implied market capitalization, peer comparison, and sensitivity.          |
| `governance`           | Board, management, ownership, escrow, and governance assessment.                                   |
| `risks_and_catalysts`  | Evidence-linked risks and catalysts with likelihood and horizon; risks also include severity.      |
| `outlook`              | IPO-day, first-week, first-two-weeks, and first-month outlooks.                                    |
| `references`           | Canonical source registry used by every nested `reference_ids` field.                              |

Each analysis section includes a summary, data quality, sourced facts, assumptions, data gaps, and source IDs. Each
outlook period identifies whether it is observed, forecast, or unavailable; its period end, direction, optional
price and return ranges, confidence, rationale, drivers, risks, assumptions, gaps, and source IDs. Each reference
includes source metadata, publication and access timestamps, its canonical HTTPS URL, and `is_verified`.

Upcoming AU/US assessments include a provisional subjective overview, stance, and directional forecasts even when
factual evidence is sparse. When the issue price is available, all four horizons include subjective base-case trading
ranges anchored to that price; percentage returns are calculated from the price bounds and issue price. These are
conditional scenarios, not established fair values, guaranteed trading bounds, or personalized recommendations.
For ranged offers, the lower issue-price bound remains the anchor; analysis discloses that the final issue price
and realized returns may differ.
Without an issue-price anchor, the overview and directional views remain available, but absolute price and return
ranges are null.
US assessments distinguish hypothetical offer-price allocation returns from aftermarket-entry returns; IPO
allocations and the offer price may not be accessible to a caller.

Subjectivity labels and cautions use the existing summary/rationale, `assumptions`, and `data_gaps` fields.
Evidence quality and source-verification flags remain unchanged by the need to provide an opinion; low evidence
quality is not itself a reason to suppress a future view.

### `GET /events/start_new_listings_async` and `GET /events/poll_new_listings_async`

Run the new-listings request in the background. Task state and results expire after one hour.
Equivalent requests for the same market may reuse an existing task.

| Endpoint | Parameter | Type  | Required | Description                                         |
|----------|-----------|-------|----------|-----------------------------------------------------|
| Start    | `country` | query | Yes      | Country used when starting; supports `AU` and `US`. |
| Poll     | `task_id` | query | Yes      | Task ID returned by the start endpoint.             |

```bash
# Start an AU task (use country=US for the US market)
curl 'http://localhost:8000/events/start_new_listings_async?country=AU'

# Poll a task
curl 'http://localhost:8000/events/poll_new_listings_async?task_id=<TASK_ID>'
```

Starting a task returns HTTP `202`:

```json
{
  "status": 202,
  "message": "Task started",
  "extra": {
    "task_id": "opaque-task-id",
    "state": "RUNNING"
  }
}
```

Polling returns:

| HTTP status | Task state  | Result                                                                                        |
|-------------|-------------|-----------------------------------------------------------------------------------------------|
| `202`       | `RUNNING`   | The task is still running.                                                                    |
| `200`       | `COMPLETED` | The standard new-listings payload in `data`.                                                  |
| `500`       | `FAILED`    | The background task failed.                                                                   |
| `404`       | —           | The task ID is unknown or expired.                                                           |
| `422`       | —           | A start omitted `country` or supplied a country other than `AU` or `US`; no task was created. |

The start request requires a supported country.

---

## AI

AI features use one HTTP verb consistently across each endpoint group: `VERB /endpoint` runs synchronously,
`VERB /start_<feature>_async` starts a background task, and
`VERB /poll_<feature>_async?task_id=<TASK_ID>` polls it. The event endpoints follow the same convention.

Asynchronous POST start requests require a valid JSON body. Missing bodies return HTTP `400`;
invalid bodies return HTTP `422`. A rejected start request does not return a task ID.

### `GET /ai/vendors`

Get the list of available AI vendors and supported API tiers and models.

No parameters required.

**Example:**

```bash
curl 'http://localhost:8000/ai/vendors'
```

---

### `POST /ai/analyze_dividend_event`

Analyze a dividend event using historical metrics and sourced research, with assessments of dividend-capture
and post-dividend-discount strategies. Estimates are gross and pre-tax.

| JSON field                                           | Required | Description                                                        |
|------------------------------------------------------|----------|--------------------------------------------------------------------|
| `symbol`                                             | Yes      | Yahoo Finance (`CBA.AX`) or `EXCHANGE:CODE` (`NASDAQ:AAPL`) symbol. A bare code such as `AAPL` defaults to a US stock. |
| `ex_date`                                            | Yes      | Ex-dividend date in `YYYY-MM-DD` format.                           |
| `dividend_amount`                                    | Yes      | Positive finite gross dividend per share.                          |
| `transaction_costs.dividend_capture_per_share`       | No       | Non-negative round-trip per-share cost; defaults to zero.          |
| `transaction_costs.post_dividend_discount_per_share` | No       | Non-negative round-trip per-share cost; defaults to zero.          |
| `holding_period_days`                                | No       | Calendar-day analysis window from 1 through 365; defaults to 28.   |

**Example:**

```bash
curl -X POST 'http://localhost:8000/ai/analyze_dividend_event' \
  -H 'Content-Type: application/json' \
  -d '{"symbol":"NASDAQ:AAPL","ex_date":"2026-08-10","dividend_amount":0.26}'
```

The response keeps ex-date open/close/intraday-low drops and later drawdown separate. It also returns
recovery estimates for the pre-ex close and both strategy break-even targets, source-linked research, independent
strategy assessments, and one of `DividendCapture`, `PostDividendDiscount`, `NoClearWinner`, or
`InsufficientInsights`. `Complete` means the workflow completed, not that every evidence-adjusted estimate was
obtainable. When evidence is insufficient, those estimates may be `null` while strategy assessments remain
and the recommendation is `InsufficientInsights`; this does not make the overall analysis `Failed`.
An unsuccessful analysis can return HTTP `502` with historical metrics and `analysis_status=Failed`.

Invalid market or event inputs return HTTP `400`; insufficient historical data returns HTTP `422`;
an unavailable analysis returns HTTP `502`.

Results with caveats use `analysis_status=CompleteWithWarnings`. Read `validation_warnings` and
the affected strategy's `data_gaps` for details.

### `POST /ai/start_analyze_dividend_event_async` and `POST /ai/poll_analyze_dividend_event_async`

Start dividend-event analysis in the background using the same JSON body as the synchronous endpoint, then call the
poll endpoint with the returned task ID in the `task_id` query parameter. Task state and results expire after one
hour.

Starting without a request body returns immediate HTTP `400` and does not create a task.

```bash
# Start a task
curl -X POST 'http://localhost:8000/ai/start_analyze_dividend_event_async' \
  -H 'Content-Type: application/json' \
  -d '{"symbol":"NASDAQ:AAPL","ex_date":"2026-08-10","dividend_amount":0.26}'

# Poll a task
curl -X POST 'http://localhost:8000/ai/poll_analyze_dividend_event_async?task_id=<TASK_ID>'
```

Polling returns:

| HTTP status | Task state  | Result                                              |
|-------------|-------------|-----------------------------------------------------|
| `202`       | `RUNNING`   | The task is still running.                          |
| `200`       | `COMPLETED` | The standard dividend-analysis payload in `data`.   |
| `400`       | `FAILED`    | Market or event input validation failed.            |
| `422`       | `FAILED`    | Insufficient historical data prevented analysis.    |
| `502`       | `FAILED`    | Analysis is unavailable; historical metrics may remain available. |
| `500`       | `FAILED`    | An unexpected background task failure occurred.     |
| `404`       | —           | The task ID is unknown or expired.                 |

---

### `POST /ai/analyze_ticker`

Return market context, current sourced research, four price forecasts, and a generic
holding-aware `BUY`, `HOLD`, or `SELL` recommendation.

**Request Body (JSON):**

| Field             | Type                         | Required | Description                                                                                                                    |
|-------------------|------------------------------|----------|--------------------------------------------------------------------------------------------------------------------------------|
| `symbol`          | `string`                     | Yes      | Yahoo Finance (`CBA.AX`) or `EXCHANGE:CODE` (`NASDAQ:AAPL`) symbol; bare codes such as `AAPL` default to US stocks. Normalized to uppercase, maximum 32 characters, and no whitespace. |
| `current_holding` | `TickerHoldingInput \| null` | No       | Optional current holding for a holding-aware recommendation.                                                                |

`TickerHoldingInput` contains:

| Field        | Type    | Required | Description                                                                   |
|--------------|---------|----------|-------------------------------------------------------------------------------|
| `num_shares` | `float` | Yes      | Positive finite number of shares or units held.                               |
| `avg_price`  | `float` | Yes      | Positive finite average acquisition price in the security's trading currency. |

**Example:**

```bash
curl -X POST 'http://localhost:8000/ai/analyze_ticker' \
  -H 'Content-Type: application/json' \
  -d '{
    "symbol": "NASDAQ:AAPL",
    "current_holding": {"num_shares": 10, "avg_price": 185.50}
  }'
```

The response `data` is a `TickerAnalysis` object containing:

- a verified quote, historical-return, volatility, technical, benchmark, peer, and analyst snapshot;
- holding value, cost basis, unrealized P/L, return, and break-even price when a holding is supplied;
- source-linked research for business profile, financial performance, valuation, recent developments, catalysts,
  risks, market consensus, and asset-specific considerations;
- exactly four forecasts in `OneWeek`, `TwoWeeks`, `OneMonth`, and `ThreeMonths` order, with
  calendar dates, directions, and return percentages;
- one generic recommendation. `BUY` contains only `buy_range`, `SELL` contains only `sell_range`, and `HOLD`
  contains neither;
- aggregate data quality, explicit data gaps, validation warnings, and cited sources with
  source IDs and attribution-verification flags.

Recommendation scope is `NewPosition` without a holding and `ExistingHolding` with one.
Insufficient overall data can only produce `HOLD`.

| HTTP status | Meaning                                                                                          |
|-------------|--------------------------------------------------------------------------------------------------|
| `200`       | Structured analysis completed.                                                                   |
| `422`       | Request validation failed, or the symbol/security type is invalid or unsupported.                |
| `502`       | The ticker analysis is unavailable. |

### `POST /ai/start_analyze_ticker_async` and `POST /ai/poll_analyze_ticker_async`

Run ticker analysis in the background. Start a task with the same JSON request body as
`/ai/analyze_ticker`, then post to the poll endpoint with the returned task ID. Task state and results expire after
one hour.

Starting without a request body returns immediate HTTP `400`; an invalid request body returns HTTP `422`. Neither
case creates a task.

| Endpoint | Parameter    | Location  | Required | Description                              |
|----------|--------------|-----------|----------|------------------------------------------|
| Start    | request body | JSON body | Yes      | `AnalyzeTickerRequest`.                  |
| Poll     | `task_id`    | query     | Yes      | Task ID returned by the start endpoint.  |

```bash
# Start a task
curl -X POST 'http://localhost:8000/ai/start_analyze_ticker_async' \
  -H 'Content-Type: application/json' \
  -d '{"symbol": "NASDAQ:AAPL"}'

# Poll a task
curl -X POST 'http://localhost:8000/ai/poll_analyze_ticker_async?task_id=<TASK_ID>'
```

Polling returns:

| HTTP status | Task state  | Result                                                              |
|-------------|-------------|---------------------------------------------------------------------|
| `202`       | `RUNNING`   | The task started or is still running.                               |
| `200`       | `COMPLETED` | The standard structured ticker-analysis payload in `data`.          |
| `422`       | `FAILED`    | The symbol or security input is invalid or unsupported.        |
| `502`       | `FAILED`    | The ticker analysis is unavailable. |
| `500`       | `FAILED`    | The background task failed unexpectedly.                            |
| `404`       | —           | The task ID is unknown or expired.                                 |

---

### `POST /ai/build_portfolio`

Construct one research-backed target portfolio from a required investor theme. With no positive-share positions the
portfolio is constructed from scratch; otherwise positive starting holdings provide seed context.

**Request Body (JSON):**

| Field                | Type                 | Required | Description                                                                                                                                    |
|----------------------|----------------------|----------|------------------------------------------------------------------------------------------------------------------------------------------------|
| `country`            | `string`             | Yes      | ISO code or country name, from 2 through 64 characters.                                                                                        |
| `investor_theme`     | `string`             | Yes      | Non-blank goals, constraints, preferences, horizon, risk context, and optional total or recurring investment budget; maximum 4,000 characters. |
| `current_allocation` | `PortfolioHolding[]` | No       | Up to 50 starting positions; defaults to `[]`, and zero-share positions are ignored.                                                           |

Each `PortfolioHolding` object:

| Field               | Type   | Description                                                                           |
|---------------------|--------|---------------------------------------------------------------------------------------|
| `ticker`            | string | Required Yahoo Finance (`CBA.AX`) or `EXCHANGE:CODE` (`NASDAQ:AAPL`) symbol; bare codes such as `AAPL` default to US stocks. Maximum 32 characters. |
| `num_shares`        | float  | Non-negative finite share count; positive construction holdings must be whole shares. |
| `avg_price`         | float  | Non-negative finite average purchase price; defaults to zero.                         |
| `market_price`      | float  | Optional positive current market price per share.                                     |
| `target_allocation` | float  | Optional target allocation from `0` through `1`.                                      |
| `tags`              | string | Optional holding metadata, limited to 500 characters.                                 |

**Example:**

```bash
curl -X POST 'http://localhost:8000/ai/build_portfolio' \
  -H 'Content-Type: application/json' \
  -d '{"country": "AU", "investor_theme": "growth with moderate risk and a recurring budget of AUD 1,000 per month"}'
```

Unknown request fields, including `rebalance_plan`, are rejected. Duplicate normalized request tickers are also
rejected. Positive starting holdings are verified against current market data; duplicate canonical tickers and
mixed-currency seeds are invalid.

The service extracts at most one budget from `investor_theme`. A total budget is one new-cash amount added on top of
existing holdings. A recurring budget sizes the next contribution only and is never multiplied by its frequency or
investment horizon. Ambiguous multiple amounts and supplied recurring amounts without a weekly, fortnightly,
monthly, quarterly, or annual frequency return `422`. A seeded budget must use the verified seed portfolio currency;
a scratch budget must use the selected country's primary currency. The flow does not perform foreign-exchange
conversion.

When no budget is supplied for a seeded portfolio, the service infers a next-iteration recurring budget at 10% of
verified market value. It increases that assumption to at most 15% only when doing so enables a whole-share purchase.
The response marks this with `budget.is_inferred=true`. When neither a budget nor current holdings are supplied, the
target portfolio is still returned but `action_plan` is `null`.

The `data` object contains:

| Field                     | Description                                                                                         |
|---------------------------|-----------------------------------------------------------------------------------------------------|
| `result_type`             | `PortfolioConstruction`; discriminator used by the analyze-portfolio response union.                |
| `as_of`                   | Timezone-aware finalization timestamp.                                                              |
| `construction_status`     | `Complete` or `CompleteWithWarnings`.                                                               |
| `construction_mode`       | `Scratch` or `Seeded`.                                                                              |
| `country`                 | Normalized ISO 3166-1 alpha-2 country code.                                                         |
| `investor_theme`          | Goals and preferences guiding the target portfolio.                                                |
| `summary`                 | Concise explanation of the target portfolio.                                                        |
| `verified_seed_holdings`  | Verified positive starting holdings; empty in `Scratch` mode.                                       |
| `target_portfolio`        | Three through 20 researched target positions whose `allocation` values sum to `1.0`.                |
| `action_plan`             | Prioritized implementation steps, or `null` when no budget or holdings support executable actions.  |
| `overall_data_quality`    | `High`, `Medium`, `Low`, or `Insufficient`.                                                         |
| `data_gaps`               | Evidence gaps and limitations affecting the portfolio.                                              |
| `validation_warnings`     | Source-verification warnings.                                                                       |
| `references`              | Canonical HTTPS sources cited by target positions.                                                  |

Each target position contains `ticker`, optional `company_name`, `allocation`, `role`, `rationale`, and
`reference_ids`.

The `action_plan` contains:

| Field                | Type                    | Description                                                                     |
|----------------------|-------------------------|---------------------------------------------------------------------------------|
| `budget`             | `PortfolioBudget`       | Supplied or inferred new-money budget.                                          |
| `summary`            | `string`                | Brief implementation sequence.                                                  |
| `budget_utilized`    | `float`                 | New-money budget spent on whole-share purchases.                                |
| `unallocated_amount` | `float`                 | New-money budget remaining after whole-share sizing.                            |
| `steps`              | `PortfolioActionStep[]` | One action per target or verified seed ticker, highest priority first.          |

`PortfolioBudget` contains `budget_type` (`NotProvided`, `Total`, or `Recurring`), `is_inferred`, optional positive
`amount`, three-letter `currency`, optional supplied `frequency` (`Weekly`, `Fortnightly`, `Monthly`, `Quarterly`, or
`Annually`), and `source_text`. For inferred budgets, `frequency` is null and `source_text` explains the
assumption. When `budget_type` is `NotProvided`, `is_inferred` is false and the remaining detail fields are null.

Each action step contains `priority`, `action` (`EXIT`, `TRIM`, `BUY`, `ACCUMULATE`, or `HOLD`), `ticker`, optional
`company_name`, executable `instruction`, optional whole-share `quantity`, optional verified `market_price`, optional
`estimated_amount`, optional `target_allocation`, brief `reasoning`, and `reference_ids`.

- `EXIT` is a highest-priority `SELL ALL` instruction for a seeded holding omitted from the target.
- Total and recurring budgets both size only new purchases on top of existing holdings.
- A recurring budget covers exactly the next contribution iteration.
- Retained target holdings are `HOLD`, never `TRIM`; new money is directed toward underweight targets.
- `BUY` and `TRIM` quantities are positive whole numbers. Fractional trading is never assumed.
- `ACCUMULATE` identifies a target for which the current budget cannot buy one whole share.
- Without a budget or current holdings, `action_plan` is `null` rather than inventing BUY quantities or costs.

### `POST /ai/start_build_portfolio_async` and `POST /ai/poll_build_portfolio_async`

Build a portfolio in the background. Start a task with the same JSON request body as
`/ai/build_portfolio`, then post to the poll endpoint with the returned task ID. Task state and results expire after
one hour.

Starting without a request body returns immediate HTTP `400` and does not create a task.

| Endpoint | Parameter            | Location  | Required | Description                                             |
|----------|----------------------|-----------|----------|---------------------------------------------------------|
| Start    | `current_allocation` | JSON body | No       | Optional existing holdings used when starting a task.   |
| Start    | `country`            | JSON body | Yes      | Country context.                                        |
| Start    | `investor_theme`     | JSON body | Yes      | Required non-blank investor theme.                      |
| Poll     | `task_id`            | query     | Yes      | Task ID returned by the start endpoint.                 |

```bash
# Start a task
curl -X POST 'http://localhost:8000/ai/start_build_portfolio_async' \
  -H 'Content-Type: application/json' \
  -d '{"country": "AU", "investor_theme": "growth with moderate risk"}'

# Poll a task
curl -X POST 'http://localhost:8000/ai/poll_build_portfolio_async?task_id=<TASK_ID>'
```

Polling returns:

| HTTP status | Task state  | Result                                                          |
|-------------|-------------|-----------------------------------------------------------------|
| `202`       | `RUNNING`   | The task is still running.                                      |
| `200`       | `COMPLETED` | The standard build-portfolio payload in `data`.                 |
| `422`       | `FAILED`    | Request semantics or verified seed holdings are invalid.        |
| `502`       | `FAILED`    | The requested portfolio result is unavailable. |
| `500`       | `FAILED`    | An unexpected background error occurred.                        |
| `404`       | —           | The task ID is unknown or expired.                             |

---

### `POST /ai/spotlight_portfolio`

Assess a portfolio's material risks and return up to four ranked risk actions.
Risk levels are limited to `Critical`, `High`, and `Medium`.

**Request Body (JSON):**

| Field                | Type                 | Required | Description                                                                                |
|----------------------|----------------------|----------|--------------------------------------------------------------------------------------------|
| `country`            | `string`             | Yes      | ISO code or country name, from 2 through 64 characters.                                    |
| `current_allocation` | `PortfolioHolding[]` | Yes      | One through 50 positions; at least one position must have a positive share count.          |
| `investor_theme`     | `string`             | Yes      | Non-blank risk tolerance, horizon, goals, constraints, and relevant portfolio preferences. |

Each `PortfolioHolding` object:

| Field               | Required | Description                                                                                          |
|---------------------|----------|------------------------------------------------------------------------------------------------------|
| `ticker`            | Yes      | Yahoo Finance (`CBA.AX`) or `EXCHANGE:CODE` (`NASDAQ:AAPL`) symbol; bare codes such as `AAPL` default to US stocks. Maximum 32 characters. |
| `num_shares`        | No       | Non-negative finite share count; defaults to zero.                                                   |
| `avg_price`         | No       | Non-negative finite average purchase price; defaults to zero.                                        |
| `market_price`      | No       | Positive client price used only when authoritative market data has no usable price.                  |
| `target_allocation` | No       | Target portfolio weight from `0` through `1`.                                                        |
| `tags`              | No       | Optional holding metadata, limited to 500 characters.                                                |

Duplicate request tickers, unknown securities, duplicate canonical symbols, and mixed-currency portfolios are
rejected. Zero-share positions are ignored, but at least one positive-share position is required.

**Example:**

```bash
curl -X POST 'http://localhost:8000/ai/spotlight_portfolio' \
  -H 'Content-Type: application/json' \
  -d '{
    "country": "AU",
    "investor_theme": "growth with moderate risk",
    "current_allocation": [
      {"ticker": "CBA.AX", "num_shares": 10, "avg_price": 150.0, "market_price": 160.9, "target_allocation": 0.35, "tags": "bank"},
      {"ticker": "BHP.AX", "num_shares": 20, "avg_price": 40.0, "market_price": 61.24, "target_allocation": 0.30, "tags": "resources"},
      {"ticker": "CSL.AX", "num_shares": 15, "avg_price": 90.0, "market_price": 97.91, "target_allocation": 0.35, "tags": "healthcare"}
    ]
  }'
```

The `data` object contains:

| Field                   | Description                                                                                        |
|-------------------------|----------------------------------------------------------------------------------------------------|
| `as_of`                 | Timezone-aware analysis timestamp.                                                                 |
| `analysis_status`       | `Complete` or `CompleteWithWarnings`.                                                              |
| `portfolio_empty`       | `false` for successful analyses; requests without positive-share positions are rejected.           |
| `overall_data_quality`  | `High`, `Medium`, `Low`, or `Insufficient`.                                                        |
| `snapshot`              | Verified holdings, allocations, valuation, price source, P/L, target drift, and verification gaps. |
| `risks`                 | Up to four ranked `PortfolioSpotlightRiskAction` objects.                                          |
| `rebalance_recommended` | `YES` when any risk requires rebalancing; otherwise `NO`.                            |
| `data_gaps`             | Analysis-level evidence gaps.                                                                      |
| `validation_warnings`   | Analysis caveats and source-attribution warnings.                                            |
| `references`            | Canonical HTTPS sources cited by the returned risks.                                               |

Each risk includes `rank`, `level`, `action_timing`, `risk`, `action`, `affected_tickers`,
`requires_rebalance`, `confidence`, `data_gaps`, and `reference_ids`. Timing is fixed by risk level:
`Critical` means `AsSoonAsPossibleWithinOneWeek`, `High` means `WithinOneToTwoWeeks`, and `Medium` means `Monitor`.
The API returns only the `YES`/`NO` rebalance recommendation, not a rebalance plan.

At least one positive-share position is required. An omitted or empty portfolio, or a portfolio
containing only zero-share positions, returns HTTP `422`. An unavailable risk analysis returns HTTP `502`.

### `POST /ai/start_spotlight_portfolio_async` and `POST /ai/poll_spotlight_portfolio_async`

Run the same portfolio risk analysis in the background. Start a task with the same JSON request body as
`/ai/spotlight_portfolio`, then post to the poll endpoint with the returned task ID. Task state and results expire
after one hour.

Starting without a request body returns immediate HTTP `400` and does not create a task.

| Endpoint | Parameter    | Location  | Required | Description                             |
|----------|--------------|-----------|----------|-----------------------------------------|
| Start    | Request body | JSON body | Yes      | Spotlight request.                      |
| Poll     | `task_id`    | query     | Yes      | Task ID returned by the start endpoint. |

```bash
# Start a task
curl -X POST 'http://localhost:8000/ai/start_spotlight_portfolio_async' \
  -H 'Content-Type: application/json' \
  -d '{
    "country": "AU",
    "investor_theme": "growth with moderate risk",
    "current_allocation": [
      {"ticker": "CBA.AX", "num_shares": 10, "avg_price": 150.0, "target_allocation": 1.0}
    ]
  }'

# Poll a task
curl -X POST 'http://localhost:8000/ai/poll_spotlight_portfolio_async?task_id=<TASK_ID>'
```

Polling returns:

| HTTP status | Task state  | Result                                              |
|-------------|-------------|-----------------------------------------------------|
| `202`       | `RUNNING`   | The task is still running.                          |
| `200`       | `COMPLETED` | The standard spotlight-portfolio payload in `data`. |
| `422`       | `FAILED`    | Portfolio input validation failed.                  |
| `502`       | `FAILED`    | The portfolio risk analysis is unavailable.        |
| `500`       | `FAILED`    | The background task failed.                         |
| `404`       | —           | The task ID is unknown or expired.                 |

---

### `POST /ai/analyze_portfolio`

Build a target portfolio or review existing holdings using the supplied goals and current allocation.
The response's `result_type` identifies whether the result is a portfolio construction or review.

**Request Body (JSON):**

| Field                | Type                 | Required | Description                                                                                          |
|----------------------|----------------------|----------|------------------------------------------------------------------------------------------------------|
| `current_allocation` | `PortfolioHolding[]` | No       | Up to 50 submitted positions, including optional zero-share positions.                               |
| `country`            | `string`             | Yes      | Market country as an ISO code or country name.                                                       |
| `investor_theme`     | `string`             | Yes      | Non-blank goals, strategy, constraints, risk context, and optional budget; maximum 4,000 characters. |
| `rebalance_plan`     | `boolean`            | No       | Include execution actions when a major rebalance is recommended; defaults to `false`.                |

Each `PortfolioHolding` object:

| Field               | Type             | Description                                                               |
|---------------------|------------------|---------------------------------------------------------------------------|
| `ticker`            | `string`         | Required Yahoo Finance (`CBA.AX`) or `EXCHANGE:CODE` (`NASDAQ:AAPL`) symbol; bare codes such as `AAPL` default to US stocks. Maximum 32 characters. |
| `num_shares`        | `number`         | Non-negative whole-share count; defaults to zero.                         |
| `avg_price`         | `number`         | Non-negative finite average purchase price; defaults to zero.             |
| `market_price`      | `number \| null` | Optional positive fallback price when current market data is unavailable. |
| `target_allocation` | `number \| null` | Optional caller target from zero through one.                             |
| `tags`              | `string \| null` | Optional holding metadata; maximum 500 characters.                        |

**Example:**

```bash
curl -X POST 'http://localhost:8000/ai/analyze_portfolio' \
  -H 'Content-Type: application/json' \
  -d '{
    "current_allocation": [
      {"ticker": "AAPL", "num_shares": 50, "avg_price": 150.0, "market_price": 195.0, "target_allocation": 0.3},
      {"ticker": "MSFT", "num_shares": 30, "avg_price": 280.0, "market_price": 420.0, "target_allocation": 0.3},
      {"ticker": "GOOGL", "num_shares": 20, "avg_price": 120.0, "market_price": 175.0, "target_allocation": 0.4}
    ],
    "country": "US",
    "investor_theme": "Long-term growth with moderate risk and a monthly USD 1000 contribution",
    "rebalance_plan": true
  }'
```

**Response `data`:**

`result_type` discriminates the response union:

- `PortfolioConstruction` returns the structured construction object documented under `/ai/build_portfolio`.
- `PortfolioReview` returns a verified snapshot, `LongTerm` or `Swing` strategy, normalized budget,
  structured strengths and risks, one emoji-prefixed role and review per holding, a validated target portfolio,
  target turnover, `rebalance_recommended` (`YES` or `NO`), and canonical references when a usable review is available.

`review_status` is `Complete`, `CompleteWithWarnings`, or `Failed`. A failed review returns HTTP `502`,
retains `result_type="PortfolioReview"` and includes `error.code` and a safe `error.message`. It has
`overall_data_quality="Insufficient"`, empty findings, targets and references, and `action_plan=null`.
Known request, verified snapshot and budget metadata may remain; unavailable metadata and financial
metrics are null or omitted. A failed review is not an empty or risk-free portfolio.

`CompleteWithWarnings` may retain provisional findings when supporting information is inconclusive or
inaccessible. Those findings are not confirmed facts. Affected holdings and topics appear in `data_gaps`
and `validation_warnings`; data quality is no higher than `Low` and affected strength, risk and holding-review
confidence is capped at 60. Provisional research alone cannot justify an `EXIT` or a new holding.
Source `is_verified` describes provider attribution, not confirmation of each cited claim.

| `error.code` | Meaning and caller action |
|--------------|---------------------------|
| `Timeout` | The review could not finish within the available time; retry later. |
| `RateLimited` | Analysis is temporarily rate limited; retry later. |
| `VerificationUnavailable` | Current holdings could not be verified against available market data; check the symbols and retry later. |
| `AnalysisUnavailable` | No complete supported review is available; retry when data or service availability improves. |

A usable review recommends a major rebalance when the target exits a holding, introduces a holding, or has at least 20%
one-way turnover.

| `rebalance_plan` | `rebalance_recommended` | `action_plan`    |
|------------------|-------------------------|------------------|
| `false`          | `YES`                   | `null`           |
| `true`           | `YES`                   | `Rebalance` plan |
| `false`          | `NO`                    | `Growth` plan    |
| `true`           | `NO`                    | `Growth` plan    |

Action plans contain a normalized budget, balanced new-money/sale/purchase/cash ledger, and prioritized typed actions:
`HOLD`, `TRIM`, `EXIT`, `BUY_MORE`, `INTRODUCE`, or `ACCUMULATE`. Every action includes reasoning. Long-term reviews
never emit `TRIM`; they use `EXIT` only for validated critical risk or structural change. A supplied total budget is
new cash on top of current holdings, a recurring budget funds only the next iteration, and an omitted budget is
inferred at 10% of verified market value, rising to 15% only when that enables a whole-share purchase.

Invalid themes, conflicting strategy cues, budgets, holdings, or currencies return HTTP `422`.
Unavailable construction results also return HTTP `502`; their existing error response is unchanged.

### `POST /ai/start_analyze_portfolio_async` and `POST /ai/poll_analyze_portfolio_async`

Run the same portfolio construction or review in the background. Start with the same request body as
`/ai/analyze_portfolio`, then post to the poll endpoint with the returned task ID. Task state expires after one hour.
Starting without a request body returns immediate HTTP `400` and does not create a task.

| Endpoint | Parameter            | Location  | Required | Description                                               |
|----------|----------------------|-----------|----------|-----------------------------------------------------------|
| Start    | `current_allocation` | JSON body | No       | Holdings to review; when empty, a new portfolio is built. |
| Start    | `country`            | JSON body | Yes      | Country context.                                          |
| Start    | `investor_theme`     | JSON body | Yes      | Non-blank investor context.                               |
| Start    | `rebalance_plan`     | JSON body | No       | Whether to generate a major-rebalance plan when needed.   |
| Poll     | `task_id`            | query     | Yes      | Task ID returned by the start endpoint.                   |

```bash
# Start a task
curl -X POST 'http://localhost:8000/ai/start_analyze_portfolio_async' \
  -H 'Content-Type: application/json' \
  -d '{
    "country": "US",
    "current_allocation": [
      {"ticker": "AAPL", "num_shares": 50, "avg_price": 150.0, "target_allocation": 1.0}
    ],
    "investor_theme": "Long-term growth with a monthly USD 1000 contribution",
    "rebalance_plan": true
  }'

# Poll a task
curl -X POST 'http://localhost:8000/ai/poll_analyze_portfolio_async?task_id=<TASK_ID>'
```

Polling returns:

| HTTP status | Task state  | Result                                              |
|-------------|-------------|-----------------------------------------------------|
| `202`       | `RUNNING`   | The task is still running.                          |
| `200`       | `COMPLETED` | The standard analyze-portfolio payload in `data`.   |
| `422`       | `FAILED`    | Request, strategy, budget, or holdings are invalid. |
| `502`       | `FAILED`    | Analysis is unavailable; failed reviews retain their `Failed` result and error details in `data`. |
| `500`       | `FAILED`    | The background task failed.                         |
| `404`       | —           | The task ID is unknown or expired.                 |

---

## Precious Metals (Troy Ounce)

### `GET /toz/gold/quote`

Get current gold price.

| Parameter  | Type  | Required | Default | Description                        |
|------------|-------|----------|---------|------------------------------------|
| `currency` | query | No       | `USD`   | Currency code (e.g. `AUD`, `EUR`). |

**Example:**

```bash
curl 'http://localhost:8000/toz/gold/quote?currency=AUD'
```

---

### `GET /toz/gold/history`

Get historical gold prices.

| Parameter  | Type  | Required | Default | Description                |
|------------|-------|----------|---------|----------------------------|
| `currency` | query | No       | `USD`   | Currency code.             |
| `days`     | query | No       | `30`    | Number of days of history. |

**Example:**

```bash
curl 'http://localhost:8000/toz/gold/history?currency=AUD&days=90'
```

---

### `GET /toz/silver/quote`

Get current silver price.

| Parameter  | Type  | Required | Default | Description    |
|------------|-------|----------|---------|----------------|
| `currency` | query | No       | `USD`   | Currency code. |

**Example:**

```bash
curl 'http://localhost:8000/toz/silver/quote?currency=AUD'
```

---

### `GET /toz/silver/history`

Get historical silver prices.

| Parameter  | Type  | Required | Default | Description                |
|------------|-------|----------|---------|----------------------------|
| `currency` | query | No       | `USD`   | Currency code.             |
| `days`     | query | No       | `30`    | Number of days of history. |

**Example:**

```bash
curl 'http://localhost:8000/toz/silver/history?currency=EUR&days=7'
```

---

## Health & Root

### `GET /`

Returns the public welcome message:

```json
{
  "status": 200,
  "message": "Welcome to the FinHub API!"
}
```

### `GET /health`

Reports whether the FinHub API is reachable. This does not assess financial-data availability:

```json
{
  "status": 200,
  "message": "ok"
}
```

### `GET /info`

Returns application identity, version, and the server-local wall-clock time at response creation
in `data`:

```json
{
  "status": 200,
  "message": "ok",
  "data": {
    "app_name": "FinHub API",
    "app_description": "A developer-first financial API hub for stock market data.",
    "version": "0.16.5",
    "server_time": "2026-11-16 15:57:05"
  }
}
```

`server_time` is generated independently for every request in fixed-width
`YYYY-MM-DD HH:MM:SS` form, using the server's local timezone and second precision. It deliberately
does not include a timezone suffix.
