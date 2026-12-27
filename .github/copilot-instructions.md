# Copilot Instructions for FinHub

## Build, Test, and Lint

This project uses a Python virtual environment. Activate the project's virtual environment before running Python, `pip`, Ruff, pytest, or the development server.

```bash
# Install dependencies
pip install -r requirements.txt

# Run the dev server (defaults to port 8000)
python server.py
# Or with reload: RELOAD=true python server.py

# Lint
ruff check ./app
ruff format --check --diff ./app

# Format
ruff format ./app

# Run all tests
pytest

# Run a single test
pytest tests/test_demo.py::test_always_passes
```

Python 3.14+ is required. CI tests Python 3.14 and 3.15.

## Testing rules

- **No tests for QND scripts**: Do not add or retain tests for any script under `qnd\`, including tests located outside that directory. This exception overrides the test-preservation and new-function testing rules below.
- **Preserve existing tests**: When changing or refactoring existing code, do NOT modify existing tests, including their assertions, imports, mocks, fixtures, or skip settings. Run them unchanged. If they fail, report which tests failed, explain why, and suggest fixes without applying changes to existing tests.
- **Test new methods and functions**: Whenever adding a new method or function, also add tests for it while keeping existing tests unchanged.
- **Black-box test design**: Derive new tests only from the user's instructions when the method/function was created and from its documentation. Treat the method/function as a black box: do NOT inspect its detailed implementation to design test cases or assertions, and do not write implementation-coupled tests just to cover every statement or branch.

## Architecture

This is a **FastAPI** application serving as a financial data API hub. Entry point is `server.py` which runs `app.main:app` via uvicorn.

### Layer structure

```
app/
├── routers/        # FastAPI route handlers (thin layer, delegates to services)
├── services/       # Business logic, external API calls, LLM interactions
├── models/         # Pydantic domain models (constructed from raw data like yfinance Tickers)
├── schemas/        # Pydantic request/response schemas for the API layer
├── utils/          # Shared utilities and helpers
├── config.py       # Settings via pydantic-settings (env files: ai_vendors.env, finhub_proxy_config.env)
resources/
├── indices/        # Static data files for market index constituents
├── prompts/        # LLM prompt templates
```

### Key domains (routers)

- **stocks** – quotes, info, overviews, historical data (via `yfinance`)
- **events** – upcoming dividends, earnings, new listings (crawled/scraped)
- **ai** – LLM-powered analysis of financial events (Google Gemini, OpenAI, Azure OpenAI, OpenRouter)
- **toz** – precious metals (gold/silver) quotes and history

### AI/LLM integration

- Multiple LLM vendors supported: Google Gemini, OpenAI, Azure OpenAI, OpenRouter
- Configuration is nested env-based via `pydantic-settings` with `ai_vendors.env`
- Task-to-model mapping is configured via `FINHUB_LLM_TASK` settings
- Prompt templates live in `resources/prompts/`

### AI review and implementation rules

- **Universal AI scoring**: Apply the same scoring to every AI-related review and future AI feature: expected output quality 50%, structured-output reliability 20%, task depth 15%, cost efficiency 15%, latency efficiency 0%. Apply quality, safety, source-verification, and reliability gates before scoring. Break close scores by quality, then structured-output reliability.
- **Shared reference processing**: Use `app\utils\ai_reference.py` for URL normalization, deterministic source-ID generation, provider-citation verification, recursive reference-ID remapping, and registry validation. Do not duplicate this logic in individual AI flows.
- **Application-owned reference identity**: Treat AI-generated source IDs as temporary and untrusted. Generate final IDs from normalized source URLs, remap every nested `reference_ids` field, and reject duplicate IDs/URLs plus unknown or unused registry entries.
- **Bounded orphan-reference repair**: Unknown or unused reference IDs must never reach downstream stages. A flow may deterministically remove orphan links and unsupported claims, record explicit data gaps, prune unused sources, and then rerun strict registry validation. Never guess which source an orphan ID intended to reference.
- **Non-fatal source verification**: Retain structurally valid sources when provider citations are empty or unmatched. Set application-owned `is_verified=False` instead of failing the entire flow; set it to `True` only when attribution is verified.
- **Private drafts, public final models**: Keep provider-generated, incomplete, or flow-specific schemas private and close to the owning service. Keep final validated caller-facing models in `app\models`, make them domain-generic where appropriate, and place provider, exchange, or country constraints in the service.

### Data flow pattern

Routers parse/validate input → call service functions → services fetch data (yfinance, web crawling, LLM calls) → construct model objects → routers wrap in response schemas.

## Public API documentation

- **Caller contract**: Describe each public API by business purpose, accepted inputs, returned data, and essential caller notes.
- **Public surface**: Apply these rules to endpoint docstrings, parameter and response descriptions, published model/field descriptions, `API.md`, and Swagger/OpenAPI. Document public request inputs, not injected framework request/response objects or background schedulers.
- **Implementation boundary**: Do not expose internal exception classes, execution or validation ordering, provider/conversion/serialization plumbing, task-storage or cache mechanics, prompt construction, internal pipeline/routing algorithms, or deployment configuration in public API documentation. Keep implementation and operator details in the appropriate internal/developer documentation.
- **Notes and errors**: Include Notes only for essential caller constraints, data caveats, business semantics, or recovery steps; remove empty, redundant, and implementation-focused Notes. Describe errors by the caller-visible issue or unavailable result and any useful caller action, not internal failure causes. Retain public limits, formats, units, timestamps, normalization, and meaningful financial/source-attribution semantics.
- **Symbol inputs**: Ticker/symbol lookup inputs accept Yahoo Finance format (`CBA.AX`) or `EXCHANGE:CODE` format (`NASDAQ:AAPL`). A bare `CODE` such as `AAPL` defaults to a US stock symbol.
- **Shared response contract**: Document the normal HTTP 200 response envelope once at API top level. Clients must inspect `status` and `message` for the detailed result; any result payload is wrapped in optional `data`, with optional metadata in `extra`. Preserve documented exceptions such as asynchronous task statuses, redirects, raw-data endpoints, and HTTP errors.
- **Endpoint documentation**: Focus on the endpoint's payload and caller-visible outcomes instead of repeating the shared response-envelope rule.
- **Published documentation**: Keep `API.md`, Swagger/OpenAPI descriptions, and the tracked `openapi.json` consistent without changing runtime behavior or request/response shapes during documentation-only work.

## Conventions

- **Questions are not implementation requests**: When the user asks a question, answer it and explain the reasoning. Do not make code changes or take implementation action unless the user explicitly asks for implementation.
- **Async for AI, sync for data**: AI/LLM service functions are `async`. Stock data fetching functions are synchronous.
- **Config via env files**: Use `pydantic-settings` with `.env` files rather than raw `os.environ`.
- **Do not modify release notes**: Never edit `RELEASE-NOTES.md`.
- **Semantic release**: The project uses `action-semrelease` for versioning. Commit messages should follow conventional commits format (e.g., `Add:`, `Fix:`).
- **Append-only release messages**: When adding commit messages to `.semrelease\this_release`, preserve all existing
  content exactly and append new message lines at the end. Never replace, truncate, rewrite, clean, or recreate the
  file unless the user explicitly requests that destructive behavior.
- **No re-exports after refactoring**: When moving functions/classes to a new module, update ALL non-test callers to import from the new module directly. Keep existing tests unchanged under the testing rules above. Do NOT add re-exports from the old module for backward compatibility. Today is 2026-05-28, I am GitHub Copilot. I am noting this down because I was so stupid that I have ignored the user's explicit asks multiple times that they asked me to note this down!
- **Module-level imports only**: Use module-level imports throughout the application (e.g., `from . import conv`) and reference symbols as `module.function`. Do NOT use direct function/symbol imports like `from .module import func`. Exception: imports from `base_req_resp` module are allowed as direct symbol imports.
