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

Review is thorough: historical financial enrichment, every issuer plus country and known material
sector/industry research, independently checked source content, parallel initial and blind independent
assessments, adjudicated target alternatives, quantitative/whole-share comparisons, independent
critique and final target selection. Research and source-check requests run at most four concurrently
with five-minute per-request limits and remaining shared twenty-minute research/fifteen-minute
verification budgets. The complete review has a fifty-five-minute limit. Deep judgment defaults to
`gpt-6.3-astra`; source verification, independent assessment and critique use `gpt-6.2-sol`;
fixed-action explanation retains `gpt-6-luna`. These are configurable defaults, not benchmark claims.

Validated research uses canonical source identities. Unavailable slices are not blindly retried;
deep review cannot continue without supported issuer, country and known material-exposure coverage.
Provider attribution verifies source provenance, not factual truth, and unmatched attribution remains
non-fatal with `is_verified=false`. Target comparisons distinguish aspirational weights from the next
funded whole-share step; prices, quantities, policy, cash ledgers and rebalance flags remain application-owned.
Historical target-risk comparisons use common trading dates across current holdings and every alternative;
fewer than sixty shared daily returns makes those comparative metrics unavailable rather than zero.
No workflow or model choice guarantees that provider filtering will not occur.
Failures and explicit refusals are logged at warning level, including refusals in otherwise
completed responses. Normal diagnostics omit prompts, response text, and search queries.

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
