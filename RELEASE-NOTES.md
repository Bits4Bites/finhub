# FinHub release notes

## 2026-12-26 - v0.19.0

### Added/Refactoring/Deprecation

- Feat(market/index): add index members endpoint
- Feat(market/index): add index quote endpoint
- Feat(stocks): support full VN exchanges (HOSE, HNX, UPCOM)
- Feat(stocks/index,market/index): deprecate index constituent endpoints

## 2026-11-25 - v0.18.0

### Added/Refactoring/Deprecation

- Feat(clients/.NET): expose earnings financials in event contracts
- Refactor(clients/.NET): reorganize event models by domain
- Refactor(models): reorganize market event models by domain

### Fixed/Improvements

- Patch(ai_helper): log provider refusal and failure diagnostics
- Patch(ai_tasks): disengage Sol by default, route light tasks to Luna and heavy tasks to Terra
- Patch(clients/.NET): accept omitted nullable response fields
- Patch(crawler/cache): set page content cache expiration to 1 hour
- Patch(msai_spotlight_portfolio): improve validation diagnostics and bound reference-repair warnings

## 2026-11-19 - v0.17.1

### Added/Refactoring/Deprecation

- Refactor(events/upcoming_dividends): refactor fetching upcoming dividends flow
- Refactor(events/upcoming_earnings): refactor fetching upcoming earnings flow

## 2026-11-16 - v0.17.0

### Added/Refactoring/Deprecation

- Feat(ai): add tokenomics mode configuration (env FINHUB_LLM_TOKENOMICS_MODE)
- Feat(ai/new_listings): provide subjective ASX forecasts despite sparse evidence
- Feat(ai/new_listings): reduce token usage under Economy tokenomics mode
- Feat(ai/new_listings): return all valid ASX listings and cap analysis attempts
- Feat(events/new_listings): support IPO issue-price ranges
- Feat(events/new_listings): support fetching US listing events
- Refactor(crawler): fall back to Playwright on HTTP failures and skip 4xx retries

## 2026-11-09 - v0.16.5

### Fixed/Improvements

- Patch(ai): refresh OpenAI and Azure model catalogs and migrate task defaults to GPT-6/6.1

## 2026-11-06 - v0.16.4

### Added/Refactoring/Deprecation

- Feat(api): add /info endpoint to expose application metadata

## 2026-11-05 - v0.16.3

### Fixed/Improvements

- Patch(runtime): migrated to Python 3.14+

## 2026-11-04 - v0.16.1

### Fixed/Improvements

- Patch(CodeQL): fix CodeQL warnings
- Patch(crawler): prevent HTTP requests and delays from blocking the event loop
- Patch(deps): upgrade dependencies

## 2026-11-02 - v0.16.0

### Added/Refactoring/Deprecation

- Feat(AI): add configurable OpenAI request throttling and retries
- Feat(AI): add task-level reasoning and web search
- Feat(AI/analyze-dividend-event): rebuild feature with evidence-backed dividend-event research and analysis
- Feat(AI/analyze-ticker): rebuild feature with structured deep research and analysis
- Feat(AI/build-portfolio): rebuild feature with structured theme-aware research, analysis and action plan
- Feat(AI/review-portfolio): rebuild feature with structured theme-aware research, analysis and action plan
- Feat(AI/spotlight-portfolio): rebuild feature with structured theme-aware research and analysis
- Feat(async): deduplicate identical task starts
- Feat(async): split APIs into start and poll routes
- Feat(client/dotnet): add AI-vendor API contracts
- Feat(client/dotnet): add analyze-dividend-event API contracts
- Feat(client/dotnet): add analyze-ticker API contracts
- Feat(client/dotnet): add build-portfolio API contracts
- Feat(client/dotnet): add market-index API contracts
- Feat(client/dotnet): add new-listings API contracts
- Feat(client/dotnet): add review-portfolio API contracts
- Feat(client/dotnet): add spotlight-portfolio API contracts
- Feat(client/dotnet): add stock and precious-metals API contracts
- Feat(client/dotnet): add upcoming market-event API contracts
- Refactor(AI): introduce shared ReferenceSource model for source identity
- Refactor(AI): standardize prompt execution execution with reasoning, web search and response JSON schema
- Refactor(api): organize models and schemas by domain
- Refactor(proxy): centralize FinHub proxy mode handler

### Fixed/Improvements

- Fix(AI/new-listings/async): reject unsupported country before task creation
- Impr(AI/new-listings): rebuild feature with deep research and analysis

## 2026-08-12 - v0.15.0

### Added/Refactoring/Deprecation

- Feat(events): Add async endpoint for upcoming dividends event.
- Feat(events): Add async endpoint for upcoming earnings event.
- Feat(events): Add async endpoint for new listings event.
- Feat(ai): Add async endpoint for analyzing dividend event.
- Feat(ai): Add async endpoint for analyzing ticker.
- Feat(ai): Add async endpoint for building portfolio.
- Feat(ai): Add async endpoint for spotlighting portfolio.
- Feat(ai): Add async endpoint for analyzing portfolio.

### Fixed/Improvements

- Patch(server): Remove env.NUM_WORKERS, server always runs in single process mode.
- Impr: Add cache utilities.
- Impr(crawler): Cache fetched webpage content for 24 hours.
- Impr: Add cache support to service ai_get_asx_new_listings.
- Impr: Add cache support to service ai_analyze_div_event.
- Impr: Add cache support to service ai_analyze_ticker.
- Impr: Add cache support to service ai_build_portfolio.
- Impr: Add cache support to service ai_spotlight_portfolio.
- Impr: Add cache support to service ai_review_portfolio.
- Impr(spotlight portfolio): Skip spotlight analysis if portfolio has no holdings.
- Impr(analyze portfolio): Switch to portfolio building if portfolio has no holdings.

## 2026-08-06 - v0.14.4

### Fixed/Improvements

- Patch(review-portfolio): Minor prompt update.
- Patch(cache): Update cached static market indices.

## 2026-07-29 - v0.14.3

### Added/Refactoring/Deprecation

- Feat: Add a public endpoint for cached market index data.

### Fixed/Improvements

- Impr(review-portfolio): Generate portfolio rebalance plans only when a major rebalance is needed.

## 2026-07-29 - v0.14.2

### Fixed/Improvements

- Patch(build-portfolio): minor prompt change.
- Patch(review-portfolio): simplify prompt to build and execute rebalance plan.

## 2026-07-27 - v0.14.1

### Added/Refactoring/Deprecation

- Feat(review-portfolio): Add optional parameter to build rebalance plans.

## 2026-07-21 - v0.14.0

### Added/Refactoring/Deprecation

- Feat(utils): Add country-to-currency-symbol conversion.

### Fixed/Improvements

- Impr(ai): Include localized currency symbols and average prices in build/review/spotlight portfolio prompts.
- Fix(ai): Default missing ASX listing price and capital values to zero.

## 2026-07-16 - v0.13.1

### Fixed/Improvements

- Impr(AI): Spotlight portfolio - rank risks by severity (Critical/High/Medium/Low), prioritize actionable Critical/High actions, and move the one-line SUMMARY to the end.

## 2026-07-07 - v0.13.0

### Added/Refactoring/Deprecation

- Feat(API): New API to fetch historical stock price data for a given ticker symbol.

### Fixed/Improvements

- Patch(API/service): Remove the upper limit of 366 days for get_gold_history and get_silver_history.

## 2026-07-06 - v0.12.6

### Added/Refactoring/Deprecation

- Feat(events): Add public_offer_close_date field to ASX new listing events.
- Feat(events): Change ASX listing outlook periods to first day, first week, first 2 weeks, and first month.

## 2026-06-29 - v0.12.5

### Fixed/Improvements

- Patch: Add temperature configuration per AI task.
- Patch: Update prompts for Build/Review/Spotlight Portfolio features.

## 2026-06-25 - v0.12.4

### Fixed/Improvements

- Impr: Update service ai_spotlight_portfolio prompt to return clearer actions.
- Impr: Update service ai_spotlight_portfolio/ai_build_portfolio/ai_review_portfolio prompts.

## 2026-06-18 - v0.12.3

### Fixed/Improvements

- Impr: Minor prompt change for ai_review_portfolio and ai_spotlight_portfolio.

## 2026-06-17 - v0.12.2

### Fixed/Improvements

- Patch: Log fetch duration in fetch_webpage_content and fetch_webpage_content_playwright
- Patch(API): API get_new_listings no longer adheres to FINHUB_PROXY_MODE

## 2026-06-17 - v0.12.1

### Fixed/Improvements

- Fix: Proxy settings with playwright and cloudscraper.
- Patch: FINHUB_FETCH_WEBSITE_VIA_PROXY default to False.

## 2026-06-17 - v0.12.0

### Added/Refactoring/Deprecation

- Feat: Add proxy support when fetching website content.

### Fixed/Improvements

- Fix: Fix exception where YF does not return data for mutualfund tickers.

## 2026-06-16 - v0.11.1

### Added/Refactoring/Deprecation

- Feat: Protect endpoints with X-API-Key authentication via request header.

## 2026-06-14 - v0.11.0

### Added/Refactoring/Deprecation

- Feat(API, services): Add new API spotlight_portfolio.

### Fixed/Improvements

- Fix(CodeQL): Fix CodeQL warnings.
- Fix: Add MUTUALFUND to the list of supported asset types.
- Fix(services): analyse_dividend_event no longer raises error if asset type is not supported.
- Impr(build_portfolio, analyze_portfolio): Add additional field tags to class HoldingTicker.
- Fix(scheduler): Fix qnd.qnd_update_asx_indices to fetch ASX indices from the correct source.
- Patch: Add new field normalized_symbol to SymbolBase.

## 2026-06-02 - v0.10.0

### Added/Refactoring/Deprecation

- Refactor: Reorganize models, routers, schemas and services.
- Add(test): Unit tests for toz service & router
- Add(test): Unit tests for stocks service & router
- Feat(api): Add API to analyze a given stock.
- Refactor(api): Separate APIs to build new portfolios and analyze/review existing ones.
- Feat(service): Rework services that use AI to build/review portfolios.
- Refactor(api, service): Rework API analyze_dividend_event.
- Refactor(api, service): Rework API get_new_listings.

### Fixed/Improvements

- Impr(lint): Migrate lint tool to ruff.

## 2026-05-15 - v0.9.0

### Added/Refactoring/Deprecation

- (Feat) Client can now specify a custom provider/model when making requests, overriding the default settings.
- (Feat) New API /ai/vendors to list available AI vendors and supported API tiers and models.

### Fixed/Improvements

- (Impr) Update AI client configurations with updated list of models and providers.
- (Fix) Correctly redirect to next instance in proxy mode.
- (Fix) Fix API response for /ai/analyze_portfolio/
- (Impr) Review and Improve/Optimize prompt templates.

## 2026-05-12 - v0.8.0

### Added/Refactoring/Deprecation

- (Feat) API /ai/analyze_portfolio can be used to build new portfolio.

## 2026-05-07 - v0.7.2

### Fixed/Improvements

- (Patch) Refactor & Fix error 401 with AzureOpenAI client.

## 2026-05-06 - v0.7.1

### Fixed/Improvements

- (Fix) API /ai/analyze_portfolio outputs invalid fields.

## 2026-05-06 - v0.7.0

### Added/Refactoring/Deprecation

- (Feat) New API to analyze portfolio.

## 2026-05-05 - v0.6.4

### Fixed/Improvements

- (Fix) Edge case where a ticker has recently listed and has no price history.

## 2026-04-29 - v0.6.3

### Fixed/Improvements

- (Patch) Fix CodeQL warnings.
- (Impr) Added field asset_type to SymbolOverview

## 2026-04-23 - v0.6.2

### Fixed/Improvements

- (Impr) Add payout_frequency field to SymbolDividend.

## 2026-04-17 - v0.6.1

### Fixed/Improvements

- (Patch) Authenticate AzureOpenAI with SP

## 2026-04-12 - v0.6.0

### Added/Refactoring/Deprecation

- (Feat) Add OpenRouter client
- (Feat) Add APIs to return list of companies in an index
- (Feat) Add new API to analyze a dividend event
- (Feat) Add proxy mode
- (Refactor) Move event APIs to a new endpoint /events

### Fixed/Improvements

- (Impr) Cache AU market indexes locally (ASX20, ASX50, ASX100, ASX200, ASX300)
- (Impr) Cache VN market indexes locally (VN30, VN100, HNX30)
- (Impr) Cache US market indexes locally (NASDAQ100, SP500, SP400, SP600)
- (Impr) Add event analysis to API /events/new_listings
- (Patch) Code cleanup

## 2026-03-14 - v0.5.1

### Fixed/Improvements

- (Fix) Fix stock symbol to EXCHANGE:CODE format.

## 2026-03-14 - v0.5.0

### Added/Refactoring/Deprecation

- (Feat) APIs to get Gold/Silver price.

## 2026-03-13 - v0.4.0

### Added/Refactoring/Deprecation

- (Feat) New API to fetch stock quote at a given date.

### Fixed/Improvements

- (Patch) Set auto_adjust=False when fetching ticker history.
- (Patch) Return dividend info in stock history.
- (Patch) Improve responses with datetime fields.
- (Improvement) APIs to fetch upcoming events use LLM only when necessary.

## 2026-03-09 - v0.3.3

### Fixed/Improvements

- (Patch) start_date = current_date - 2 when scraping dividend events.

## 2026-03-09 - v0.3.2

### Fixed/Improvements

- (Patch) Specify User Agent when fetching website content.
- (Patch) Update date range when fetching dividend data.

## 2026-03-06 - v0.3.1

### Fixed/Improvements

- (Patch) Update API endpoints with better naming conventions.

## 2026-03-05 - v0.3.0

### Added/Refactoring/Deprecation

- (Feat) Scrape VN dividend data from VietStock.
- (Feat) Scrape new listings from ASX.

### Fixed/Improvements

- (Fix) Using Playwright async on Windows with uvicorn reload enabled.
- (Patch) Optimize tokens used scraping dividend/distribution/earnings events.

## 2026-03-03 - v0.2.0

### Added/Refactoring/Deprecation

- (Feat) Scrape AU/US dividend data from TipRanks.
- (Feat) Scrape AU/US earnings data from TipRanks.

## 2026-02-26 - v0.1.3

### Fixed/Improvements

- (Patch) Fix typo.

## 2026-02-26 - v0.1.2

### Fixed/Improvements

- (Patch) Fix incoming dividends model fields.
- (Patch) Accept variants of country codes/names.

## 2026-02-25 - v0.1.1

### Fixed/Improvements

- (Patch) Refactor & Optimize AI-assisted function to get incoming events.

## 2026-02-23 - v0.1.0

### Added/Refactoring/Deprecation

- (Feat) AI-assisted to check incoming earnings/dividend/distribution events for markets AU/US/VN.

## 2026-02-16 - v0.0.7

### Fixed/Improvements

- (Patch) Increase history data to 90 days.

## 2026-02-16 - v0.0.6

### Fixed/Improvements

- (Patch) Add 30 days history to StockHistory.

## 2026-02-12 - v0.0.5

### Fixed/Improvements

- (Patch) Add field yesterday_volume to StockHistory.
- (Patch) Temporarily remove field rsi14_history_daily from StockHistory.

## 2026-02-12 - v0.0.4

### Added/Refactoring/Deprecation

- (Feat) Add API to return overview info of a symbol.

## 2026-02-11 - v0.0.3

### Added/Refactoring/Deprecation

- (Feat) Add Stock history info.

## 2026-02-10 - v0.0.2

### Added/Refactoring/Deprecation

- (Feat) Add API to get stock symbol info.
- (Feat) Add dividend info.

## 2026-02-06 - v0.0.1

### Added/Refactoring/Deprecation

- (Feat) API to fetch stock quotes for a given list of stock symbols.
