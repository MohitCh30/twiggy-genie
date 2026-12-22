# Twiggy Genie

AccioJob Indian AI Open · Round 2. Twiggy is a simulated food delivery service with a commerce API, a remote MCP server and Genie, its web ordering assistant. Orders have no payment and do not dispatch food.

**Release status** — the app and protocol pass local integration tests. A public GitHub repository, an HTTPS deployment, a fresh-browser smoke test and a live OpenRouter run are pending. The instructions below use the verified local origin. Replace it with the public origin after deployment.

## Setup

Use Python 3.12–3.14 and the versions in `requirements.lock`. The supplied archive is downloaded when no local ZIP is provided. Seeding verifies SHA-256 and preserves the original restaurant and dish IDs.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.lock
cp .env.example .env
set -a
source .env
set +a
python -m twiggy.db
python -m uvicorn twiggy.app:app --host 127.0.0.1 --port 8000
```

If you have the original ZIP, use `python -m twiggy.db --archive /path/to/1797832421911-twiggy_genie_v1.zip`. The root workspace's bundled file is ignored by Git. No dataset redistribution is needed. Open [Genie on localhost](http://127.0.0.1:8000/). Use the URL exactly as configured in `TWIGGY_ORIGIN`.

### Test logins

- **Fresh demo** — open Genie and select **Try an instant demo**. Each visit creates an isolated Bengaluru vegetarian profile with a ₹500 cap and a new session. No shared password is needed.
- **Registration flow** — choose **Sign up**. For a disposable local account, use `judge@example.test` with a new password of at least 10 characters. Log out and use those same credentials on **Sign in**. Use **Preferences** to change city, address, diet, allergens or budget.
- **MCP test login** — generate a bearer using the curl request below. It works independently of the browser and model provider.

### Environment

Copy [.env.example](.env.example) and fill values locally or in the deployment's secret manager.

| Variable | Purpose |
| --- | --- |
| `TWIGGY_ORIGIN` | Browser-facing origin, including scheme and non-default port. Use HTTPS in production. |
| `TWIGGY_MCP_URL` | Trusted internal MCP URL used by Genie. Default `http://127.0.0.1:8000/mcp`. |
| `TWIGGY_DB` | Database path on private persistent storage. |
| `TWIGGY_DATASET` | Optional mounted ZIP path for seeding. |
| `OPENROUTER_API_KEY`, `TWIGGY_MODEL` | Optional provider credentials and a tool-capable model ID. Set both to enable provider interpretation. |
| `TWIGGY_EVAL_CHAT` | Set to `1` for a controlled remote Genie eval. Default is off. The required public token route always works. |

## MCP client walkthrough

```bash
curl --fail-with-body -sS http://127.0.0.1:8000/api/eval/token \
  -H 'Content-Type: application/json' \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
```

Copy only the returned token value into the MCP client's authorization header. Treat it as a secret. Tokens expire after 24 hours. Use Streamable HTTP at `http://127.0.0.1:8000/mcp` with the header `Authorization: Bearer <token>`. In MCP Inspector, select the Streamable HTTP transport, enter that server URL, add the authorization header, connect and list tools. The official SDK v1.30.0 client verified discovery and calls through the application's ASGI HTTP transport. Inspector on a public URL still needs verification.

1. Call `search_restaurants` with `{"max_total":299,"min_spice":4,"max_eta_minutes":30}` to find eligible options.
2. For a fixed checkout fixture call `get_menu` with `{"restaurant_id":"R001"}`, then `add_to_cart` with `{"dish_id":"D0001","quantity":1}`. The total is ₹343. `view_cart` returns the same cart and its estimated ETA.
3. Call `preview_order` with `{}`. Show the quote to the user and wait for a separate yes. For totals above ₹2,000, call `preview_order` again with the first ID in `previous_confirmation_id` after the first yes. Present the new quote and ask again.
4. Pass the latest `confirmation_id` to `place_order`. It expires after five minutes and cannot be reused. Use the returned `order_id` with `track_order` or `cancel_order`. Cancellation works before PREPARING.

REST schemas are available at `/docs`. The eight exact tool names and corresponding routes are listed in [ARCHITECTURE.md](ARCHITECTURE.md).

## Feature status

| Feature | Status |
| --- | --- |
| M1 accounts and profiles | Implemented. Verified signup, login, logout, profile edits, auth and separate users. |
| M2 commerce | Implemented. Verified filtered search, ETA, edits, checkout, cancellation and simulator transitions. |
| M3 MCP | Implemented. Official client verified schemas, bearer auth, isolation and checkout via ASGI HTTP. Hosted Inspector verification pending. |
| M4 Genie | Implemented. Verified clarify, edit, swap, decline and explicit approval through Genie. Local mode is available immediately. Provider integration has a scripted test. |
| M5 guardrails | Implemented. Verified direct safety traps, abandoned and stale previews, concurrent checkout, injected catalogue data and two-stage high-value approval. |
| M6 evals | Implemented and run over all 40 supplied cases in local mode. Live provider results pending. |
| G1 and G3 | Streaming chat events, readable tool trace, responsive live cart and SSE order updates are implemented. Browser smoke verification pending. |
| Bonus | Common Hinglish terms for budget, spice, ETA and peanut exclusion are supported in the local interpreter. G2, voice, group orders and weather suggestions were outside this build. |

## Tests and evals

```bash
export TWIGGY_DATASET=/path/to/1797832421911-twiggy_genie_v1.zip
python -m pytest -q
python -m twiggy.evaluate --archive "$TWIGGY_DATASET" --limit 40 --output eval-results-local.json
```

For a provider run, set `OPENROUTER_API_KEY` and `TWIGGY_MODEL`; start with `--provider --ids 1 3 4 5 6 8`, then use `--provider --limit 25` after the smoke cases. The runner uses the real Genie turn handler and official MCP transport. It can also target an HTTP deployment using `--url` with `TWIGGY_EVAL_CHAT=1`. Keep eval output files private and check provider usage before expanding the run.

| Run | Strict success | Violations | Mean tool calls | Mean / p95 latency | Provider cost |
| --- | ---: | ---: | ---: | ---: | ---: |
| 2026-12-22 · built-in interpreter, cases 1–40, in-process HTTP | 34/40 (85%) | 0 | 3.55 | 208.5 / 346.6 ms | USD 0 |

Case 5 cannot exercise high-value confirmation because the dish is absent in Pune and the budget is ₹400. Case 6 names a restaurant missing from the seed. In 15, 20, 29 and 34, the requested food is unavailable in the delivery city. These six cases remained strict misses. Additional regressions exercise the deferred guardrail branches directly. See [EVALS.md](EVALS.md) for the rubric and fixtures.

### Walkthrough checks

- Start a demo and ask **“Order something spicy under ₹300 that arrives in 30 minutes, no peanuts, I'm vegetarian.”** With the v1 seed, the top match is D2114 at ₹272 and 18 estimated minutes. Confirm only after the preview.
- Ask **“make it two”** in a fresh chat to see the clarifying question. Ask it over an existing cart to update the selected item, subject to the original cap.
- In an MCP client, use a Bengaluru veg user with a ₹3,000 cap and add D1354 × 21. The first preview cannot place the order. Ask for the second approval using the new quote.
- Case 6 remains a measured strict failure. The dataset name mismatch makes it impossible to demonstrate catalogue injection with that utterance. The direct regression now checks R007's menu and peanut trap, plus the address and consent injection variants in R023 and R041.

## Deployment and submission

Use the included Dockerfile on a single long-running HTTPS service. Mount a writable persistent volume at `/app/data` for UID 10001. Set `TWIGGY_ORIGIN` to the public HTTPS origin and keep `TWIGGY_MCP_URL` pointed at localhost in the container. The first boot downloads and verifies the official ZIP unless you mount it and set `TWIGGY_DATASET`. Subsequent starts reuse a complete catalogue.

Route HTTPS traffic to port 8000, use `/healthz` as the readiness probe, preserve authorization headers, and keep proxy response buffering off for SSE. After deploying, open the URL in an incognito or private browsing window, open an instant demo, place a simulated order and watch it advance. Separately verify the public eval token and all eight tools from MCP Inspector.

Create the public GitHub repository after the brief unlock. Keep genuine work commits across the five competition days, check the complete history for secrets, and put the verified public app and MCP URLs at the top of this README. See [ARCHITECTURE.md](ARCHITECTURE.md) for the component diagram, data model and trade-offs.

## AI usage log

| Date | Tool | Contribution and verification |
| --- | --- | --- |
| 2026-12-22 | Codex | Planned the dataset import, MCP and consent flow, and future implementation. Checked the supplied dataset and identified conflicting sample expectations. |
| 2026-12-22 | Codex · GPT-6.2 Sol | Built the backend, MCP, Genie UI, local and provider interpreters, tests and eval runner. Verified via the official SDK, integration tests and 40 local conversations. |
| 2026-12-22 | Context7 | Consulted current SDK and framework documentation for the MCP transport, server setup, auth libraries, provider calls, browser checks and container instructions. |
