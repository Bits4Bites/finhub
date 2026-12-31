[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Actions Status](https://github.com/Bits4Bites/finhub/workflows/ci/badge.svg)](https://github.com/Bits4Bites/finhub/actions)
[![Release](https://img.shields.io/github/release/Bits4Bites/finhub.svg?style=flat-square)](RELEASE-NOTES.md)

A developer-first financial API hub for stock market data and AI-assisted investing workflows.

## ✨ Features

- 📈 Stock quotes, detailed info, overviews, and historical data (via Yahoo Finance).
- 📅 Upcoming dividends (AU, US, VN), earnings (AU, US), and new listings (AU, US).
- 🤖 AI-powered ticker and dividend analysis, portfolio construction and review, risk spotlighting, and need-based rebalance plans.
- 🥇 Precious metals: gold/silver prices and historical data in multiple currencies.

## 🚀 Usage

### Requirements

- Python **3.14+** (CI tests against 3.14 and 3.15).
- Python dependencies from `requirements.txt`.
- [Playwright](https://playwright.dev/) WebKit browser (used by the event crawlers).

From a fresh checkout, create and activate a virtual environment using Python 3.14.

Windows PowerShell:

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\Activate.ps1
```

Linux/macOS:

```bash
python3.14 -m venv .venv
source .venv/bin/activate
```

Then install the runtime dependencies and browser:

```bash
python -m pip install -r requirements.txt
python -m playwright install webkit
```

On supported Linux distributions, also install WebKit's OS dependencies with
`python -m playwright install-deps webkit` (requires administrative privileges).
Install browser binaries as the account that will run FinHub, or configure the same
`PLAYWRIGHT_BROWSERS_PATH` for installation and startup.

### Run from the command line

```bash
python server.py
```

By default, the server listens on port `8000` (configurable via `LISTEN_PORT`). To enable
auto-reload during development, set `RELOAD=true`.

### Run from a pre-built Docker image

A pre-built image is published to Docker Hub as [`btnguyen2k/finhub`](https://hub.docker.com/r/btnguyen2k/finhub):

| Tag          | Description                          |
|--------------|--------------------------------------|
| `:release`   | Latest released (stable) version     |
| `:dev`       | Latest development version           |
| `:x.y.z`     | Released version `x.y.z`             |
| `:x.y.z-dev` | Development build of version `x.y.z` |

```bash
docker run --rm -p 8000:8000 btnguyen2k/finhub:release
```

### Environment variables

Configuration is provided via environment variables, conventionally grouped into `.env` files.

#### Server runtime

`server.py` reads these variables directly from the process environment; they are not loaded from
`app_config.env`.

| Variable      | Default | Description                                            |
|---------------|---------|--------------------------------------------------------|
| `LISTEN_PORT` | `8000`  | Positive integer port. Missing, blank, malformed, zero, or negative values use `8000`. |
| `RELOAD`      | `false` | Enable auto-reload on code changes (development only). |

#### Application (`app_config.env`)

| Variable         | Default | Description                                                                                                                           |
|------------------|---------|---------------------------------------------------------------------------------------------------------------------------------------|
| `FINHUB_API_KEY` | _empty_ | API key protecting `/stocks`, `/events`, `/ai`, and `/toz`. Root, health, `/info`, and `/market` remain public. Empty disables authentication. |

#### AI vendors (`ai_vendors.env`)

Configure LLM vendor credentials and available models. Keys follow the pattern
`FINHUB_LLM__<VENDOR>__<TIER>__<SETTING>`, where:

- `<VENDOR>`: `GEMINI`, `OPENAI`, `AZURE_OPENAI`, or `OPENROUTER`.
- `<TIER>`: `FREE`, `LOWCOST`, or `PREMIUM`.
- `<SETTING>`: `API_KEY`, `ENDPOINT`, or `MODELS` (comma-separated list).

Gemini, OpenAI, and OpenRouter use API-key authentication. Azure OpenAI uses its endpoint plus Azure
`EnvironmentCredential`; configure `AZURE_TENANT_ID`, `AZURE_CLIENT_ID`, and `AZURE_CLIENT_SECRET`.
`ENDPOINT` applies to Azure OpenAI and OpenRouter; Gemini and direct OpenAI use their standard endpoints.
Only route tasks to vendor tiers with the required credentials and models configured. Example:

```env
FINHUB_LLM__OPENAI__PREMIUM__API_KEY="..."
FINHUB_LLM__OPENAI__PREMIUM__MODELS="gpt-5.4, gpt-5.6-sol"
```

#### AI task routing (`ai_tasks.env`)

`FINHUB_LLM_TOKENOMICS_MODE` selects the tokenomics mode. `Economy` is case-insensitive; other or empty
values normalize to `Standard` (Economy disabled), which is also the default when unspecified.
Set it in `ai_tasks.env` or override it through the process environment.

Map each AI task to a vendor/tier/model using the pattern
`FINHUB_LLM_TASK__<TASK>__<SETTING>`, where `<SETTING>` is `VENDOR`, `TIER`, `MODEL`,
`REASONING_EFFORT`, `USE_WEB_SEARCH`, or `MAX_TOOL_CALLS`. `REASONING_EFFORT` is optional (`High`,
`Medium`, or `Low`) and uses the model default when omitted. `USE_WEB_SEARCH` is optional and defaults
to `false`. A positive `MAX_TOOL_CALLS` overrides the reasoning-dependent web-search limit.
Tasks include `ANALYZE_TICKER_*`, `BUILD_PORTFOLIO_*`, `REVIEW_PORTFOLIO_*`,
`SPOTLIGHT_PORTFOLIO_*`, `ANALYZE_DIV_EVENT_*`, and `ASX_LISTTINGS_*`. Example:

```env
FINHUB_LLM_TOKENOMICS_MODE="Economy"

FINHUB_LLM_TASK__ANALYZE_TICKER_RESEARCH__VENDOR="OpenAI"
FINHUB_LLM_TASK__ANALYZE_TICKER_RESEARCH__TIER="Premium"
FINHUB_LLM_TASK__ANALYZE_TICKER_RESEARCH__MODEL="gpt-5.4"
FINHUB_LLM_TASK__ANALYZE_TICKER_RESEARCH__REASONING_EFFORT="High"
FINHUB_LLM_TASK__ANALYZE_TICKER_RESEARCH__USE_WEB_SEARCH=True
FINHUB_LLM_TASK__ANALYZE_TICKER_RESEARCH__MAX_TOOL_CALLS=25
```

#### AI rate limiting

OpenAI, Azure OpenAI and OpenRouter calls use application-controlled waits for retryable
HTTP 429 responses. The first retry waits a random 10-20 seconds, the second 20-30 seconds,
and subsequent retries 30-40 seconds. The longest valid provider retry hint is a minimum
wait, including when it exceeds 40 seconds. The SDK's separate short 429 retries are bypassed;
its retry handling for other errors is unchanged. Quota and billing exhaustion remain non-retryable.
Within a worker, new logical calls and application-owned 429 retries sharing a configured provider,
tier and model honor the same recovery cooldown at admission. A peer's longer cooldown can extend admission
waiting, but cannot override a shorter caller deadline or force a wait beyond the retry budget.

These settings in `ai_vendors.env` are also overridable through the process environment:

```env
FINHUB_OPENAI_EXECUTION_RATE_LIMIT_MAX_WAIT_SECONDS=600
FINHUB_OPENAI_EXECUTION_RATE_LIMIT_INITIAL_BACKOFF_SECONDS=10
FINHUB_OPENAI_EXECUTION_RATE_LIMIT_MAX_BACKOFF_SECONDS=40
```

The initial backoff is the step used to generate the three delay bands; the maximum backoff
caps generated delays, not provider minimum waits. There is no fixed retry count. The elapsed
budget includes requests, queueing and waits, and retries stop when the next wait will not fit.
It is not a hard in-flight request timeout; shorter caller or portfolio-slice deadlines still apply.

#### AI diagnostics

OpenAI-compatible calls log the task/model, available response and request IDs, response status,
error codes, incomplete-response reasons, refusal counts, and output/tool types and statuses.
Azure guardrail diagnostics also include bounded recognized filter categories, severity, detection/filter
flags, source labels, and total/blocked counts. Blocking annotations take priority when truncated.
Matched text, PII details, offsets, and custom-policy details are omitted from normal diagnostics.
Portfolio Spotlight and Review use separate orchestration, prompts, task roles and final caches.
Both request original factual summaries, document locators and citations instead of source quotations.
Filtered partial responses are not used as evidence, and Azure content-filter policy is unchanged.

Spotlight is a lightweight screen: current metadata and concentration, at most four concurrent
research requests (country macro, the largest known material sector, then the largest issuer positions),
and one focused synthesis. It does not fetch histories or run AI planning, independent review,
adjudication or target design. Each research request has a five-minute limit and the complete
analysis has a ten-minute limit. The default research/synthesis model is `gpt-6.2-sol`.
Incomplete checked areas remain explicit gaps; a no-risk result is not an exhaustive clearance.

Review is thorough but uses only five AI roles: `PLAN`, `RESEARCH`, `VERIFY`, `TARGET` and `DECIDE`.
Its hybrid planner starts with deterministic mandatory coverage and optionally adds investor-specific
questions using `gpt-6-luna` on the LowCost tier. Planning has a sixty-second total deadline, including
queueing and retries, and falls back to baseline questions without changing the original theme, strategy
or budget. At most two optional candidate queries share one research request.

Historical financial enrichment remains application-owned. Review builds mandatory issuer, supplied-country
and known material-exposure assignments before any research. Web-enabled research proposes facts and direct
source URLs in five-issuer or six-topic packs; its output is provisional, not verified coverage.
Exposure packs include compact per-holding sector, industry and known sector-weight information. Different
business models require their own sourced transmission, not a generic finding copied to every holding.
Only discovery uses web tools, with Medium search context, High reasoning and a twelve-tool allowance.
`WEB_SEARCH_CONTEXT_SIZE` remains an overridable task default; omitting it preserves the reasoning-based
default for other flows.

The application captures each proposed document once and reuses successful captures for one hour.
The Review-only reader accepts public HTTPS HTML, text and text-based PDFs; it checks every DNS address
and redirect, pins the checked destination while retaining TLS hostname verification, and sends no
application credentials, cookies or proxy settings. Up to four document captures run concurrently.
Each capture has a forty-five-second limit, an eight-megabyte download cap, at most sixty PDF pages and
240,000 extracted characters. The shared Review limit is sixty-four source attempts. Inaccessible,
encrypted, scanned, oversized or unsupported documents remain unavailable; partial captures are explicit
limitations. PDF font decoding uses `pypdf[fonts]`.

Independent checks receive only deterministic, location-identified passages from those captured versions,
not another browser session. Web tools are disabled by application policy for verification, planning,
target design and final judgment even if a task's environment settings enable them. At most twenty-four
findings and twelve sources enter a verification pack; its serialized evidence and source context together
are capped at 48,000 UTF-8 bytes, with up to 8,000 bytes of passages per document. Checks must identify actual
assigned passages for every source asserted to support a confirmed finding. Packs split rather than squeezing
necessary supporting context out to accommodate longer proposals. Captured document identity and context participate in cache
keys, so a verdict cannot be reused for a different captured version.

Coverage is measured **after** independent checking. `Unconfirmed` findings and safe-source retrieval or
parsing failures (`SourceUnavailable`) remain **provisional**, not independently supported facts.
Application-owned evidence states accompany the research into both target design and independent final
judgment; they are separate from provider-attribution flags. Such uncertainty does not trigger focused
replacement or fail the entire Review. The result is `CompleteWithWarnings`, with affected holdings/topics
in `data_gaps`, data quality no higher than `Low`, and affected strength/risk/holding confidence capped at 60.
Neither EXIT nor a new holding can rely on provisional research alone: exits need Supported issuer
evidence cited for that holding; additions need Supported candidate research. Qualified provisional
context does not veto an otherwise supported exit.
Contradictions, unsafe URLs, future-dated sources, unknown identities/references and malformed passage
proof remain rejected. Unrecognized or unattempted capture failures are not silently treated as safe access failures.

Temporary research failures, missing findings and genuinely rejected evidence share at most two focused
replacement requests before optional candidates. Supported and provisional findings are retained without
re-auditing them. Only missing issuer/country/holding-exposure assignments are replaced, with
application-owned rejection feedback; an unsuccessful focused assignment
is not repeated. Filtered or invalid provider responses are not reissued to force coverage.
Discovery, capture, verification and replacements share one twenty-minute evidence window, with
five-minute AI request limits and at most twelve verification requests in total. The fifty-five-minute
whole-review limit remains. Exhaustion without usable coverage returns `Failed`, not fabricated support.
Request counts depend on bounded evidence packs rather than a separate call for every issuer and question.

One `gpt-6.3-astra` judgment produces the assessment and target alternatives. Application calculations
compare their historical risk, concentration and funded whole-share steps; one independent `gpt-6.2-sol`
judgment checks the assessment against underlying financial inputs and research, then selects an existing option.
Source verification also uses
`gpt-6.2-sol`. Independent review can reject every unsupported option rather than force an approval.
Final actions and their explanations reuse accepted judgments without another AI call.
These are configurable model defaults, not benchmark claims. Validated stages remain cached for one hour;
source checks exclude portfolio weights and budgets so content-equivalent checks can be reused.
Malformed/incomplete check identities are evicted rather than poisoning later attempts. Stage logs include
available token counts and duration, plus per-evidence provisional/rejection codes and affected tickers, without printing
source text or prompts. Protocol failures such as missing/duplicate checks or unknown passages are distinct
from unconfirmed, stale or contradicted facts.

Terminal Review failures return an application-owned `Failed` analysis instead of raising an operational
error to service callers. The result contains safe error details, Insufficient data quality, no financial
advice or action plan, and any known normalized request, verified snapshot and budget metadata.
Unknown financial metrics remain unavailable rather than zero. Invalid requests and caller cancellation
still propagate. Existing retries, focused recovery, source checks and successful-result constraints remain.
Failed analyses never enter the successful hourly result cache. The API retains HTTP 502 and includes the
failed Review in `data`; asynchronous tasks retain it with `FAILED` state, not `COMPLETED`.
Spotlight and Construction retain their existing failure behavior.

Validated research uses canonical source identities. Unavailable slices are not blindly retried;
deep review requires usable issuer, country and known material-exposure coverage, including explicitly
qualified provisional research when independent factual confirmation is unavailable.
Provider attribution verifies source provenance, not factual truth, and unmatched attribution remains
non-fatal with `is_verified=false`. Target comparisons distinguish aspirational weights from the next
funded whole-share step; prices, quantities, policy, cash ledgers and rebalance flags remain application-owned.
Historical target-risk comparisons use common trading dates across current holdings and every alternative;
fewer than sixty shared daily returns makes those comparative metrics unavailable rather than zero.
No workflow or model choice guarantees that provider filtering will not occur.
Provider failures and explicit refusals are logged at warning level, including refusals in otherwise
completed responses. Terminal Review failures log their internal cause without exposing it in the
returned error details. Normal diagnostics omit prompts, response text, and search queries.

For detailed investigation, set the **process environment variable** `LLM_DEBUG_MODE=true`
before starting the AI-task server. This additionally logs provider response bodies (up to
32,000 characters per response) and separate refusal excerpts, and prints full prompts and
completions. Debug output can contain sensitive portfolio data; use it only in a controlled
environment and disable it
after capturing the failure. Diagnostic logging does not change model selection, retries,
or response handling.

#### Node chaining (`finhub_proxy_config.env`)

Node chaining routes dividend and earnings event APIs to the configured web-crawl node, and routes new-listings
plus AI task APIs to the configured AI-task node. `/ai/vendors` always executes locally. When the corresponding
node URL is empty, the request also executes locally. `Redirect` returns HTTP `307` and the client calls the next
node. `Forward` makes the call from this server, relaying the request method, path, query, body, and end-to-end
headers, then returns the upstream status, body, and end-to-end headers. `None` executes the request locally.
When a node URL contains a base path, query, or fragment, FinHub preserves the base path as a prefix, appends the
incoming path with one separating slash, places configured query parameters before incoming query parameters, and
preserves the configured fragment.

| Variable                    | Default | Description                                           |
|-----------------------------|---------|-------------------------------------------------------|
| `FINHUB_PROXY_MODE`         | `None`  | Node-chaining mode: `None`, `Redirect`, or `Forward`. |
| `FINHUB_URL_WEB_CRAWL_NODE` | _empty_ | Next-node base URL for web-crawl event APIs.          |
| `FINHUB_URL_AI_TASK_NODE`   | _empty_ | Next-node base URL for AI-task APIs.                  |

Forwarded requests use a 600-second read timeout by default. A client can set
`X-FinHub-Forward-Timeout-Seconds` to a finite value greater than zero and no more than 86400 seconds. Connection,
write, and connection-pool timeouts remain server-controlled. An invalid timeout header returns HTTP `422`;
an upstream connection or timeout failure returns HTTP `502`.

## 📚 API

See [API.md](API.md) for full API documentation, or view the [OpenAPI spec](openapi.json).

## 🤝 Contributing

We welcome contributions from the community! Here's how you can help:

### Reporting Issues

If you find a bug or have a suggestion:

1. **Search existing issues** to avoid duplicates
2. **Create a new issue** on GitHub:
   - Go to: https://github.com/Bits4Bites/finhub/issues/new
   - Provide a clear title and description
   - Include steps to reproduce (for bugs)
   - Add relevant labels (bug, enhancement, question, etc.)

### Submitting Pull Requests

1. **Fork the repository** to your GitHub account

2. **Clone your fork** locally:
   ```bash
   git clone https://github.com/YOUR_USERNAME/finhub.git
   cd finhub
   ```

3. **Create a new branch** for your feature or fix:
   ```bash
   git checkout -b feature/your-feature-name
   # or
   git checkout -b fix/your-bug-fix
   ```

4. **Create and activate a virtual environment** as shown under [Requirements](#requirements), then install
   development dependencies:
   ```bash
   python -m pip install -r requirements-dev.txt
   python -m playwright install webkit
   ```

5. **Make your changes** following the project's coding standards

6. **Test your changes** thoroughly:
   ```bash
   # Run tests
   pytest
   
   # Run linters
   ruff check .
   ruff format --check --diff .
   ```

7. **Commit your changes** with clear, descriptive messages:
   ```bash
   git add .
   git commit -m "Add: brief description of your changes"
   ```

8. **Push to your fork**:
   ```bash
   git push origin feature/your-feature-name
   ```

9. **Create a Pull Request**:
   - Go to the original repository
   - Click "New Pull Request"
   - Select your fork and branch
   - Provide a clear title and description
   - Reference any related issues (e.g., "Fixes #123")

### Code Contribution Guidelines

- Follow [PEP 8](https://peps.python.org/pep-0008/) style guide for Python code
- Write clear, self-documenting code with appropriate comments
- Add unit tests for new features
- Update documentation as needed
- Ensure all tests pass before submitting PR
- Keep pull requests focused on a single feature or fix

## 📄 License

This project is licensed under the MIT License - see the [LICENSE.md](LICENSE.md) file for details.

## 🙏 Acknowledgments

- Thanks to all contributors who help improve this project
- Built with ❤️ by the community

## 📞 Contact & Support

- **Issues**: [GitHub Issues](https://github.com/Bits4Bites/finhub/issues)
