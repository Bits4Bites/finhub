# FinHub .NET contracts

This .NET 8 class library contains models and response schemas only. It does not implement HTTP transport.

## Restore, build, and test

From the repository root with the .NET 8 SDK installed:

```text
dotnet restore clients/dotnet/FinHub.Client.Contracts.Tests/FinHub.Client.Contracts.Tests.csproj
dotnet build clients/dotnet/FinHub.Client.Contracts.Tests/FinHub.Client.Contracts.Tests.csproj --configuration Release --no-restore --warnaserror
dotnet test clients/dotnet/FinHub.Client.Contracts.Tests/FinHub.Client.Contracts.Tests.csproj --configuration Release --no-build --no-restore
```

Building the test project builds its reference to `FinHub.Client.Contracts.csproj`, so the contracts are not built
twice. The tests use the repository-root `openapi.json` as their authority. Of the 40 OpenAPI operations, they map
all 37 client-facing operations to request and response contracts. The server-only `GET /`, `GET /health`, and
`GET /info` operations remain intentionally outside the client contract surface. The tests compare every client
component's JSON names, nullability, types, integer widths, string formats, and enum wire values. They also verify
request-body requiredness, ensure nullable members allow omission, and exercise non-obvious converters and raw
market-index payloads.

Nullable response members do not use C# `required` because the API recursively excludes `null` values, even when
OpenAPI marks those nullable fields as required. Existing non-nullable required members remain required.

Envelope responses derive from `MyPo.Shared.Api.ApiResp<TData>`. Synchronous `Extra` values use the shared
`object` contract; `System.Text.Json` materializes JSON objects as `JsonElement`, and callers can use `ExtraAs<T>()`
for a typed view. `AsyncApiResponse<TData>` remains the shared FinHub async envelope and exposes the same underlying
`extra` value as required `AsyncTaskInfo`.

## AI vendors

Vendor discovery covers:

```http
GET /ai/vendors
```

```csharp
using System.Text.Json;
using FinHub.Client.Schemas.AIVendors;

var response = JsonSerializer.Deserialize<GetAIVendorsResponse>(json);
```

`Data` is keyed by vendor identifier, and each vendor maps tier identifiers to model-name lists. Only configured
entries are returned; vendor and tier keys are normalized to uppercase. When omitted, `Data` defaults to an empty
dictionary, matching the OpenAPI default.

## Market indices

Index member profiles are available from:

```http
GET /market/index/{country}-{index}/members
```

Use labels such as `AU-ASX20`, `US-NASDAQ100`, or `VN-VN30`. The index identifier selects membership;
the country label does not filter results. The standard response envelope contains member profiles in
`Data`, with uppercase `EXCHANGE:CODE` symbols and `Name`, `Sector`, `MarketCap`, and `Country` fields.
Deserialize this response with the existing `FinHub.Client.Schemas.Stocks.GetIndexCompaniesResponse`
contract. Unsupported, unavailable, or empty indexes use application status `404` with an empty `Data` list.

Static market-index snapshots cover:

```http
GET /market/index/{index_id}
```

**Deprecated:** Clients should migrate to `GET /market/index/{country}-{index}/members`, such as
`/market/index/AU-ASX20/members`. The replacement uses the standard response envelope and member
profiles (`name` instead of `company`), does not include `date`, and reports empty or unavailable
membership with application status `404` and an empty `data` list. This endpoint remains available.

```csharp
using System.Text.Json;
using FinHub.Client.Schemas.MarketIndex;

var response = JsonSerializer.Deserialize<GetMarketIndexResponse>(json);
```

`GetMarketIndexResponse` is a direct response and does not derive from `ApiResp<TData>`. Its snapshot `Date` is a
`DateOnly`; constituents expose nullable `Sector` and `MarketCap` fields because the cached index families use
different source shapes. Market capitalization is represented as a nullable `long`.

## Stocks

Stock contracts cover:

```http
GET /stocks/quotes
GET /stocks/{symbol}/overview
GET /stocks/{symbol}/info
GET /stocks/{symbol}/history
GET /stocks/{symbol}/quote_at/{date_str}
GET /stocks/index/{index}/companies
```

**Deprecated:** Clients of `/stocks/index/{index}/companies` should migrate to
`GET /market/index/{country}-{index}/members`, such as `/market/index/US-NASDAQ100/members`.
The member profile fields are retained; unsupported, unavailable, or empty indexes use application
status `404` and an empty `data` list instead of application status `200`. The old endpoint remains available.

```csharp
using System.Text.Json;
using FinHub.Client.Schemas.Stocks;

var quotes = JsonSerializer.Deserialize<GetStockQuotesResponse>(quotesJson);
var info = JsonSerializer.Deserialize<GetSymbolInfoResponse>(infoJson);
```

`GetStockQuotesResponse.Data` is keyed by requested symbol. The overview and info contracts reuse
`TickerAssetType` because its strict wire values exactly match the stock API's asset classification. Market
capitalization, financial totals, volumes, and Unix timestamps use `long`; unformatted timestamp display values
remain strings. Optional fields preserve their OpenAPI nullability and defaults. `StockQuote.MarketPrice` is
`decimal?`: an omitted value uses `0.0m`, while an explicit JSON `null` remains null. `GetSymbolInfoDebugResponse.Data`
is a nullable `JsonElement` because that debug payload is intentionally unstructured.

## Precious metals

Gold and silver endpoints reuse the stock quote and history contracts:

```http
GET /toz/gold/quote
GET /toz/gold/history
GET /toz/silver/quote
GET /toz/silver/history
```

```csharp
using System.Text.Json;
using FinHub.Client.Schemas.Stocks;

var goldQuote = JsonSerializer.Deserialize<GetStockQuoteResponse>(goldJson);
var silverHistory = JsonSerializer.Deserialize<GetStockHistoryResponse>(silverJson);
```

Both quote endpoints use `GetStockQuoteResponse`; both history endpoints use `GetStockHistoryResponse`. The optional
`currency` query defaults to `USD`, and the history endpoints' optional `days` query defaults to `30`.

## Upcoming market events

Upcoming dividend and earnings contracts cover:

```http
GET /events/upcoming_dividends
GET /events/start_upcoming_dividends_async
GET /events/poll_upcoming_dividends_async
GET /events/upcoming_earnings
GET /events/start_upcoming_earnings_async
GET /events/poll_upcoming_earnings_async
```

```csharp
using System.Text.Json;
using FinHub.Client.Schemas.Events;

var dividends = JsonSerializer.Deserialize<GetUpcomingDividendsResponse>(dividendsJson);
var asyncEarnings = JsonSerializer.Deserialize<GetUpcomingEarningsAsyncResponse>(asyncEarningsJson);
```

Synchronous calls use `GetUpcomingDividendsResponse` or `GetUpcomingEarningsResponse`. Start an async task through
the corresponding `start_*_async` endpoint with `country` and optional `index`, then call the matching
`poll_*_async` endpoint with `task_id=<TASK_ID>`; each feature has its own async response type. Start and running
responses use HTTP `202`, completed polls can contain the event collection in
`Data`, and failed polls use HTTP `500`. Async responses require the shared `AsyncTaskInfo` metadata and strict
`TaskState`; cached tasks expire after one hour.

Dividend event models are in `FinHub.Client.Models.Dividends`, earnings event models are in
`FinHub.Client.Models.Earnings`, and both inherit `FinHub.Client.Models.Events.EventBase`.
Response schemas remain in `FinHub.Client.Schemas.Events`.

`EventBase.TimestampStr` is required and non-null for every event. It maps the unformatted `timestamp_str` wire value
and is the human-readable display label paired with the canonical Unix-seconds `Timestamp`. Its `[JsonIgnore]` computed
`DateUTC` is a UTC `DateTimeOffset` parsed from `TimestampStr` when valid and otherwise derived from `Timestamp`.
Dividend `PaymentDate` and earnings `ReportPeriod` remain strings because OpenAPI does not assign date formats.
`UpcomingDividendEvent.PaymentDate` is nullable and may be absent. Unix timestamps, traded-value metrics, and volume
metrics use `long`; sample counts, recovery-day ranges, and `Rsi14` use `int`.

An upcoming dividend can contain nullable `DividendEventMetrics` in its `Analysis` property. This dividend-domain type
contains only the current event identity, historical recovery, and technical metrics. It is intentionally distinct
from `FinHub.Client.Models.Dividends.DividendEventAnalysis` and excludes the removed AI error, search, strategy,
reasoning, sentiment, adjusted-forecast, expected-profit/loss, confidence, and risk fields.

## New listings

The new-listings contracts cover:

```http
GET /events/new_listings
GET /events/start_new_listings_async
GET /events/poll_new_listings_async
```

Deserialize synchronous and async start/poll responses with `System.Text.Json`:

```csharp
using System.Text.Json;
using FinHub.Client.Schemas.NewListings;

var response = JsonSerializer.Deserialize<GetNewListingsResponse>(json);
var asyncResponse = JsonSerializer.Deserialize<GetNewListingsAsyncResponse>(asyncJson);
```

The synchronous and start endpoints support `country=AU` and `country=US`.
Call `GET /events/start_new_listings_async?country=AU` (or `country=US`) to start a task and
`GET /events/poll_new_listings_async?task_id=<TASK_ID>` to poll it. Both operations deserialize as
`GetNewListingsAsyncResponse`; its required `Extra` property uses the shared `AsyncTaskInfo` and `TaskState`
contracts. Completed polls can include the standard listing collection in `Data`.

Nullable response properties may be absent because the API excludes `null` values. `ListingEvent` inherits the shared
required, non-null `EventBase.TimestampStr` (`timestamp_str`) contract, while `ListingEvent.IssuePrice` and
`ListingEvent.CapitalToRaise` are nullable and may be absent. The inherited `ListingEvent.DateUTC` is the ignored computed
UTC value described above; `ListingEvent.PublicOfferCloseDate` remains a string to match the current OpenAPI contract,
while formatted analysis dates use `DateOnly` or `DateTimeOffset`.

For an offer-price range, `IssuePrice` contains the lower bound and optional `IssuePriceUpper` contains the upper
bound. Fixed-price offers continue to use only `IssuePrice`.

## Dividend-event analysis

The dividend-analysis contracts cover:

```http
POST /ai/analyze_dividend_event
POST /ai/start_analyze_dividend_event_async
POST /ai/poll_analyze_dividend_event_async
```

```csharp
using System.Text.Json;
using FinHub.Client.Schemas.DividendAnalysis;

var request = new AnalyzeDividendEventRequest
{
    Symbol = "NASDAQ:AAPL",
    ExDate = new DateOnly(2026, 8, 10),
    DividendAmount = 0.26,
};

var response = JsonSerializer.Deserialize<AnalyzeDividendEventAsyncResponse>(json);
```

`TransactionCosts` defaults both per-share costs to zero, and `HoldingPeriodDays` defaults to 28. Synchronous results
use `AnalyzeDividendEventResponse`; async start and poll responses share `AnalyzeDividendEventAsyncResponse` and
reusable `AsyncTaskInfo`/`TaskState` metadata. Poll with
`POST /ai/poll_analyze_dividend_event_async?task_id=<TASK_ID>`.

## Ticker analysis

The ticker-analysis contracts cover:

```http
POST /ai/analyze_ticker
POST /ai/start_analyze_ticker_async
POST /ai/poll_analyze_ticker_async
```

```csharp
using FinHub.Client.Schemas.TickerAnalysis;

var request = new AnalyzeTickerRequest
{
    Symbol = "NASDAQ:AAPL",
    CurrentHolding = new TickerHoldingInput
    {
        NumShares = 10,
        AvgPrice = 150.0m,
    },
};
```

Results contain a verified market snapshot, an optional holding snapshot, source-linked research, exactly four fixed
forecast horizons, and a holding-aware recommendation. `TickerAssetType` and `TickerRecommendationAction` use strict
converters for their exact wire values, including `MUTUAL FUND` and `BUY`. Unformatted OpenAPI integer fields for
market volume and capitalization use `long` to accommodate real market values. Analyze Ticker `number` fields use
`decimal` or `decimal?` for financial precision, while integer counts and confidence scores remain `int`.
Synchronous calls use `AnalyzeTickerResponse`; async start and poll calls use `AnalyzeTickerAsyncResponse` with
shared task metadata.

## Portfolio construction and analysis

The construction contracts cover:

```http
POST /ai/build_portfolio
POST /ai/start_build_portfolio_async
POST /ai/poll_build_portfolio_async
```

```csharp
using FinHub.Client.Models.Portfolios;
using FinHub.Client.Schemas.PortfolioConstruction;

var request = new BuildPortfolioRequest
{
    Country = "US",
    InvestorTheme = "Durable growth with moderate risk.",
    CurrentAllocation =
    [
        new PortfolioHolding
        {
            Ticker = "NASDAQ:AAPL",
            NumShares = 10,
            AvgPrice = 150.0,
        },
    ],
};
```

`InvestorTheme` is required and `CurrentAllocation` defaults to an empty collection. The result is one
`PortfolioConstruction` with `Scratch` or `Seeded` mode, verified positive seed holdings, allocation-only target
positions, an optional budget-aware action plan, data-quality metadata, canonical references, and the
`PortfolioConstruction` result discriminator. Synchronous calls use `BuildPortfolioResponse`; async start and
query-poll calls use `BuildPortfolioAsyncResponse`.

Nullable budget details and nullable enriched holding values allow both explicit JSON `null` and omitted properties,
matching the API's null-excluding responses.

The dispatcher endpoints:

```http
POST /ai/analyze_portfolio
POST /ai/start_analyze_portfolio_async
POST /ai/poll_analyze_portfolio_async
```

use `AnalyzePortfolioResponse` and `AnalyzePortfolioAsyncResponse`. Their `Data` property is
`IPortfolioAnalysisResult`: the included JSON converter requires `result_type` and explicitly selects
`PortfolioConstruction` or `PortfolioReview`. Structured reviews include the verified snapshot, budget, strengths,
risks, per-holding recommendations, target portfolio, rebalance decision, optional action plan, data-quality
metadata, and canonical references. `AnalyzePortfolioRequest.InvestorTheme` is required,
`CurrentAllocation` defaults to an empty collection, and `RebalancePlan` defaults to `false`.

Unavailable reviews keep HTTP 502 and `result_type="PortfolioReview"` with `review_status="Failed"`.
The converter returns `PortfolioReviewFailure` for that case; it preserves `AnalysisError`, optional known
request/snapshot/budget metadata, empty analysis collections, and nullable unavailable financial metrics.
`AnalyzePortfolioReviewFailureResponse` also supports the typed HTTP 502 envelope directly.
Async responses preserve the same payload with task state `Failed` (`FAILED` on the wire).
Check for this failure variant before reading financial recommendations.

The original `PortfolioReview` required properties and getter types remain unchanged for usable reviews.
The added failure variant avoids changing existing value-type getters such as `TargetTurnover` to nullable
types, which would break already-compiled consumers. Construction and Spotlight contracts are unchanged.

## Portfolio spotlight

The portfolio-spotlight contracts cover:

```http
POST /ai/spotlight_portfolio
POST /ai/start_spotlight_portfolio_async
POST /ai/poll_spotlight_portfolio_async
```

```csharp
using FinHub.Client.Models.Portfolios;
using FinHub.Client.Schemas.PortfolioSpotlight;

var request = new PortfolioSpotlightRequest
{
    Country = "AU",
    CurrentAllocation =
    [
        new PortfolioHolding
        {
            Ticker = "CBA.AX",
            NumShares = 10,
            AvgPrice = 150.0,
            TargetAllocation = 1.0,
        },
    ],
};
```

The synchronous endpoint uses `PortfolioSpotlightResponse`. Async start and poll calls both use
`PortfolioSpotlightAsyncResponse` with shared `AsyncTaskInfo`/`TaskState` metadata. Results contain verified holdings
through the reusable `PortfolioVerifiedHolding` contract and up to four structured risk actions. `InvestorTheme` and
`CurrentAllocation` are required and have no client defaults; the allocation must contain at least one positive-share
position. Risk levels are limited to `Critical`, `High`, and `Medium`;
`PortfolioSpotlightRebalanceFlag` strictly maps the wire values `YES` and `NO`.

## Contract namespaces

- `FinHub.Client.Models.AI`: reusable AI contracts for vendor discovery, data quality, evidence, and reference sources.
- `FinHub.Client.Models.Dividends`: dividend events, historical event metrics, and dividend-analysis contracts.
- `FinHub.Client.Models.Earnings`: earnings-event contracts.
- `FinHub.Client.Models.Events`: shared market-event base contracts.
- `FinHub.Client.Models.Listings`: listing-domain contracts shared by listing APIs.
- `FinHub.Client.Models.Markets`: reusable market-index constituent contracts.
- `FinHub.Client.Models.Portfolios`: reusable holdings, construction, analysis-union, snapshot, risk, and spotlight contracts.
- `FinHub.Client.Models.Stocks`: reusable quote, history, symbol-profile, dividend, and index-company contracts.
- `FinHub.Client.Models.Tickers`: reusable ticker research, forecast, market snapshot, and recommendation contracts.
- `MyPo.Shared.Api`: reusable `ApiResp` and `ApiResp<TData>` response envelopes.
- `FinHub.Client.Schemas`: the typed async response envelope and async task metadata.
- `FinHub.Client.Schemas.AIVendors`: response schemas for AI vendor discovery.
- `FinHub.Client.Schemas.DividendAnalysis`: request and response schemas for dividend-event analysis.
- `FinHub.Client.Schemas.Events`: response schemas for upcoming dividend and earnings events.
- `FinHub.Client.Schemas.MarketIndex`: direct response schemas for cached market-index snapshots.
- `FinHub.Client.Schemas.NewListings`: schemas specific to the new-listings API.
- `FinHub.Client.Schemas.PortfolioAnalysis`: request and response schemas for the review-or-construction dispatcher.
- `FinHub.Client.Schemas.PortfolioConstruction`: request and response schemas for portfolio construction.
- `FinHub.Client.Schemas.PortfolioSpotlight`: request and response schemas for portfolio spotlight.
- `FinHub.Client.Schemas.Stocks`: stock responses, also reused by gold and silver quote/history endpoints.
- `FinHub.Client.Schemas.TickerAnalysis`: request and response schemas for ticker analysis.
