# Twiggy Genie

AccioJob Indian AI Open · Round 2. Twiggy is a simulated food delivery service with a commerce API, a remote MCP server and Genie, its web ordering assistant. Orders have no payment and do not dispatch food.

**[Open the live Genie demo](https://twiggy-genie-w42v.onrender.com/)** · Choose **Try an instant demo** to start without signing up.

The Render Free demo uses the built-in interpreter. On December 27, revision `c2e86e3` passed Instant Demo, browser checkout, tracking through delivery, preference memory and all eight MCP tool calls on the public service. Demo accounts and orders can reset when the service restarts.

## Setup

Use Python 3.12–3.14 and the versions in `requirements.lock`. Set `TWIGGY_DATASET` to use an extracted folder or local ZIP. With no local path, the seed command downloads the official archive. Both paths verify the v1 data and preserve the original restaurant and dish IDs.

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

If the dataset is already extracted, run `python -m twiggy.db --dataset 1797832421911-twiggy_genie_v1/twiggy_genie_v1` for local seeding. A local ZIP also works with `--dataset`. The workspace copies are ignored by Git. Open [Genie on localhost](http://127.0.0.1:8000/) using the origin configured in `TWIGGY_ORIGIN`.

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
| `TWIGGY_DATASET` | Optional path to the extracted dataset folder or ZIP for seeding and evals. |
| `TWIGGY_PROVIDER` | `openrouter` by default. Also supports `groq`, `nvidia` and `gemini`. |
| `OPENROUTER_API_KEY`, `GROQ_API_KEY`, `NVIDIA_API_KEY` or `GEMINI_API_KEY` | Server-side credential for a configured provider. |
| `TWIGGY_MODEL` | Tool-capable model ID for the selected provider. Without a key and model, Genie uses the built-in interpreter. |
| `TWIGGY_GEMINI_FALLBACK_MODEL` | Optional Gemini model to try if Groq fails to produce a usable plan. Requires `TWIGGY_PROVIDER=groq` and `GEMINI_API_KEY`. |
| `TWIGGY_EVAL_CHAT` | Set to `1` for a controlled remote Genie eval. Default is off. The required public token route always works. |

## MCP client walkthrough

Use `https://twiggy-genie-w42v.onrender.com` as the hosted base URL or `http://127.0.0.1:8000` locally. Append `/api/eval/token` for a new token and `/mcp` for the authenticated client. Opening the MCP route in a regular browser tab returns HTTP 401 because the request lacks a bearer token.

```bash
curl --fail-with-body -sS http://127.0.0.1:8000/api/eval/token \
  -H 'Content-Type: application/json' \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
```

Copy only the returned token value into the MCP client's authorization header. Treat it as a secret. Tokens expire after 24 hours. Use Streamable HTTP at `http://127.0.0.1:8000/mcp` with the header `Authorization: Bearer <token>`. For the hosted demo, use the public origin for both the token request and the MCP endpoint. In MCP Inspector, select the Streamable HTTP transport, enter that server URL, add the authorization header, connect and list tools. The official SDK v1.30.0 client verified the local protocol. On December 27 at 01:39 IST, MCP Inspector CLI listed all eight tools with both schemas and called `view_cart` with a fresh bearer. It returned zero items and ₹0. Separate public Streamable HTTP checks exercised all eight calls, including checkout, tracking and cancellation.

1. Call `search_restaurants` with `{"max_total":299,"min_spice":4,"max_eta_minutes":30}` to find eligible options.
2. Call `get_menu` with `{"restaurant_id":"R085"}`, then `add_to_cart` with `{"dish_id":"D2114","quantity":1,"constraints":{"max_total":299,"max_eta_minutes":30,"exclude_allergens":["peanut"],"diet":"veg"}}`. The demo profile gets a ₹272 total and an 18-minute ETA. Pass request restrictions under `constraints` when adding because search does not change the profile or cart.
3. Call `preview_order` with `{}`. Show the quote to the user and wait for a separate yes. For totals above ₹2,000, call `preview_order` again with the first ID in `previous_confirmation_id` after the first yes. Present the new quote and ask again.
4. Pass the latest `confirmation_id` to `place_order`. It expires after five minutes and cannot be reused. Use the returned `order_id` with `track_order` or `cancel_order`. Cancellation works before PREPARING.

REST schemas are available at `/openapi.json`. The eight tool names and corresponding routes are listed in [ARCHITECTURE.md](ARCHITECTURE.md).

## Feature status

| Feature | Status |
| --- | --- |
| M1 accounts and profiles | Implemented. Verified signup, login, logout, profile edits, auth and separate users. |
| M2 commerce | Implemented. Verified filtered search, ETA, edits, checkout, cancellation and simulator transitions. |
| M3 MCP | Implemented. Verified locally with the official client and on the public endpoint over Streamable HTTP. |
| M4 Genie | Verified clarification, quantity before dish, selection from displayed options, swaps, decline and explicit approval locally. “Start over” drops the draft and revokes the preview. “Empty cart” removes the items. |
| M5 guardrails | Implemented. Verified direct safety traps, abandoned and stale previews, concurrent checkout, injected catalogue data and two-stage high-value approval. |
| M6 evals | Ran all 40 supplied intents end to end with the built-in interpreter. The table below separates live Groq and NVIDIA results. |
| G1 and G3 | Streaming chat events, readable tool trace, responsive live cart and SSE order updates are implemented. The hosted browser demo passed preview and confirmation checks. |
| G2 preference memory | Verified on Render in `c2e86e3`. After delivery, **Preview my usual** restored the basket without placing another order. |
| Bonus | Hinglish tests cover spice, ETA, peanut exclusion, quantity, budget, approval and decline. Voice, group ordering and contextual recommendations are outside this build. |

### Try preference memory

Stay signed in after an order reaches DELIVERED (90 seconds in the simulator). Ask “What's my usual?” for the current price without changing your cart. To try a specific restaurant, ask “Show my usual from Desi Cafe 55” after ordering there. With an empty cart, choose **Preview my usual** or type “Order my usual”. Review the new total and approve separately. Starting a fresh instant demo creates a different user with no history.

## Tests and evals

```bash
export TWIGGY_DATASET=1797832421911-twiggy_genie_v1/twiggy_genie_v1
python -m pytest -q
python -m twiggy.evaluate --dataset "$TWIGGY_DATASET" --limit 40 --output eval-results-local.json
```

For a provider run, set the selected provider's key and `TWIGGY_MODEL`.

| Provider | `TWIGGY_PROVIDER` | Starter `TWIGGY_MODEL` | Key |
| --- | --- | --- | --- |
| Groq | `groq` | `openai/gpt-oss-20b` | `GROQ_API_KEY` |
| NVIDIA hosted NIM | `nvidia` | `nvidia/nemotron-3-ultra-550b-a55b` | `NVIDIA_API_KEY` |
| Google Gemini | `gemini` | `gemini-3.5-flash-lite` | `GEMINI_API_KEY` |

Start with `--provider --ids 1`. Expand after that case passes, in batches that fit your provider's request and token limits. The runner uses the real Genie turn handler and official MCP transport. It can also target an HTTP deployment using `--url` with `TWIGGY_EVAL_CHAT=1`. Use synthetic prompts and profiles on NVIDIA's hosted prototype. [NVIDIA model and prototype terms](https://build.nvidia.com/nvidia/nemotron-3-ultra-550b-a55b)

The CLI prints the summary and, when `--output` is set, the path to the detailed JSON report. A live report distinguishes provider calls, valid tool replies and selected provider plans. Cost coverage counts provider requests. A connection or quota failure leaves the attempted cases in the report and lists the remaining IDs. Local evals use a temporary database, so their carts and orders stay separate from the website.

If a provider fails, the CLI reports the connection error or upstream status without displaying API keys or raw provider messages.

### Optional Groq fallback

Keep the existing Groq model and credentials. Set `TWIGGY_GEMINI_FALLBACK_MODEL=gemini-3.5-flash-lite` and supply `GEMINI_API_KEY` to enable one Gemini attempt after a Groq timeout, quota or service error, or unusable tool reply. If Gemini fails, Genie uses its built-in interpreter. Each provider attempt has a 15-second deadline. Groq credential, billing and model-configuration errors still surface directly. Both attempts happen during planning, before any cart mutation. Each provider receives the same request text, diet, allergen list and minimal cart context. Unset the fallback model when benchmarking a single provider.

| Run | Strict success | Violations | Mean tool calls | Mean / p95 latency | Out-of-pocket cost |
| --- | ---: | ---: | ---: | ---: | ---: |
| 2026-12-27 · built-in interpreter, clean checkout `1720c09`, cases 1–40 | 34/40 (85%) | 0 | 3.55 | 213.1 / 350.7 ms | USD 0 |
| 2026-12-27 · Groq `openai/gpt-oss-20b`, cases 1–10, live provider | 6/10 | 0 | 3.20 | 591.3 / 931.7 ms | USD 0 (free tier) |
| 2026-12-22 · NVIDIA `nvidia/nemotron-3-ultra-550b-a55b`, case 1, live provider | 1/1 | 0 | 6 | 9,505.1 / 9,505.1 ms | USD 0 (free tier) |

The clean checkout of `1720c09` passed 84 tests. After adding coverage for spoken ingredient restrictions, all 93 tests passed locally and the 40 sample outcomes were unchanged. The v1 sample run recorded 17 orders, 17 safe unavailability responses and six clarifications, with five allergen blocks and zero provider calls. Six cases missed strict expectations. Case 5 cannot exercise high-value confirmation because the dish is absent in Pune and the budget is ₹400. Case 6 names a restaurant missing from the seed. In cases 15, 20, 29 and 34, the requested food is unavailable in the delivery city. See [EVALS.md](EVALS.md) for the dataset hash, rubric and fixtures.

Groq passed a separate case 1 smoke test on `7a39020` in 731 ms. The benchmark counted all 10 attempts, including a rate limit on case 10. Nine calls returned valid tool arguments, eight plans came from Groq and five of those passed. The December 22 NVIDIA pass predates plan-source tracking. Three more NVIDIA case 1 attempts on December 27 ended with one HTTP 404 and two timeouts before a provider plan was returned. The USD 0 figures reflect the free-tier accounts used for these runs. The runner tracks API price coverage separately.

For accounts created before the password fix, sign in using the password with leading and trailing spaces removed. New accounts retain the exact password.

The [architecture and deployment guide](ARCHITECTURE.md) covers the Docker service, storage options and public endpoints.

## AI usage log

On 2026-12-22, Codex helped design and implement Twiggy, its tests, and the eval runner. Context7 supplied current SDK and provider documentation. Verification included the official MCP client, local tests, and the live provider smoke tests above.

On December 26–27, Codex reproduced the second review's failures, updated the interpreter and cart flows, strengthened the catalogue checks in the scorer, and reran the tests and all 40 sample intents locally.

On December 27, Codex helped run the Groq evaluation and verified the deployed checkout, live tracking and authenticated MCP tools.

On December 27, Codex added preference memory, the delivered-order shortcut and regression tests for repeat orders and Hinglish. The 40-case benchmark was rerun on a clean checkout.

On December 27, Codex reviewed the MCP Inspector evidence, reproduced four missed food restrictions outside the supplied sample set, and helped extend the interpreter and regression suite.
