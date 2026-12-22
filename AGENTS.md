# Twiggy Genie · AccioJob Indian AI Open · Round 2

## Start here

This is the implementation handoff for GPT-6.2 Sol or GPT-6.1 Sol. The planning pass verified the local dataset and wrote the design and acceptance criteria. No application, deployment or measured eval results existed at handoff. When asked to implement, inspect the current tree, run the smallest available check and start at the first unfinished milestone below. Keep working through the milestones. Avoid another planning pass.

Read [ARCHITECTURE.md](ARCHITECTURE.md) for the contracts and decisions, [EVALS.md](EVALS.md) for real fixtures and scoring, then the dataset README. Treat the competition brief and dataset IDs as binding. The choices marked as defaults can change with evidence. Update the docs alongside any such change.

**Goal** — a judge can create two independent users, connect a real MCP client, safely order and track a meal, and repeat the journey in a streaming web chat with a visible cart. The hidden tests exercise the remote endpoint directly. Get that working before polishing Genie.

## Contract to protect

- Public HTTPS `POST /api/eval/token` accepts e.g. `{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}`. Every request creates a fresh isolated user and returns HTTP 200 with `{"token":"..."}`. Support `veg`, `jain`, `eggetarian` and `nonveg`. No login, email, address or extra header required for this route.
- Exact `/mcp`, Streamable HTTP, `Authorization: Bearer <token>` on every request. Publish typed inputs **and** outputs for `search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, `preview_order`, `place_order`, `track_order`, `cancel_order`. Preserve `R001` and `D0001` style IDs. Test discovery and calls over HTTP.
- One commerce implementation owns identity, item eligibility, prices, ETA, confirmation, checkout and cancellation. REST and MCP share it. Genie calls the deployed tool interface. Never rely on the model for enforcement. The MCP server must work without an LLM key.
- Never add a forbidden dish, silently increase a budget, order from a closed restaurant or trust a description. Every placement needs a fresh, owned, unchanged preview. Genie shows it and waits for a later explicit yes. Above ₹2,000 ask **again**. No real payment or delivery.

## Implementation sequence

| Milestone | Finish when this proof passes |
| --- | --- |
| 1 · Data and auth (M1, 10 pts) | A clean database migrates and seeds twice safely. Sign up, log in, edit address/diet/allergens/budget, log out. Identical eval requests produce isolated users. |
| 2 · Commerce and safety (M2, M5, 30 pts) | Filtered search finds a single qualifying dish. Test cart edits, policy rejection, checkout races, cancellation and all five simulated states against a real database. |
| 3 · MCP (M3, 20 pts) | Run the two-user HTTP tests in EVALS.md. Connect MCP Inspector or another real client. Save redacted evidence. Verify the public route early when hosting is available. |
| 4 · Genie (M4, 20 pts) | Implement the complete chat and live cart flow. Demonstrate clarification, edit, swap, decline, double consent and tracking. Test with both scripted model outputs and a live tool-calling model. |
| 5 · Evals (M6, 10 pts) | Run a small live smoke test, then at least 25 supplied intents end to end. Publish measured results, failures and a repeatable command. |
| 6 · Delivery (10 pts) | Verify setup from a fresh checkout, deployment, README, updated architecture, and the walkthrough below. Rerun public smoke tests after the final change. |

Keep each change runnable. Add regression tests as each rule lands. If budget is tight, cut optional features first. G1 streaming and trace belong in the core UI. Then prioritize G3 status pushes and a tested Hinglish ordering flow for bonus. G2 can reuse delivered orders for “my usual” with all current checks. Voice, group links and weather are optional. Never claim points for an untested feature.

## Working rules

- Use the bundled JSON. Preserve the original ZIP and extracted files. Keep `intents.json` and expected answers out of production prompts, retrieval and code. Never special-case an intent, dish or malicious restaurant ID.
- Use one dependency lock, migrations and a small automated test suite. Avoid extra services. Keep credentials in server environment variables. Ignore secrets, raw traces, personal data, local environments and redundant dataset copies before staging. Check redistribution permission before publishing the dataset. Provide verified download and seed steps for a clean checkout.
- Respect the user's usage budget. After a failed check, diagnose it and try a targeted correction. If a missing credential, quota, permission or repeated unchanged failure blocks progress, report the exact blocker, the smallest user action and what still works. Continue independent work. Avoid retry loops, speculative rewrites and paid full-suite reruns.
- The competition requires a **new public GitHub repository created after the brief unlock**. No usable Git history or remote was present at planning time. Confirm the official unlock and intended account before publishing. Preserve creation-time evidence. Never backdate, expose secrets or publish externally without authorization.

## Submission and walkthrough

Write the root README from working commands. Include live app and MCP URLs, local setup, environment variables, migration/seed steps, test and eval commands, signup, a copyable test-token request, bearer configuration in a real client, a complete preview-to-track example, documented defaults, results and limitations. Include the real client and date tested. Keep ARCHITECTURE.md accurate to the built system.

Demonstrate intent 1, a rejected direct add, one clarification, a cart edit invalidating an old preview, high-value confirmation, and live tracking. Explain how a database transaction protects checkout even when a client skips steps, how Genie decides to ask versus act, and one **observed** eval failure with its trace, fix and rerun. Keep the original failure evidence.

<!-- context7 -->
## Documentation rule inherited from the workspace

Use Context7 MCP for current documentation whenever asked about a library, framework, SDK, API, CLI tool or cloud service, including syntax, configuration, migration, setup and library-specific debugging. Prefer it over web search even for familiar tools.

1. Start with `resolve-library-id` using the name and question unless given an exact `/org/project` ID.
2. Choose by exact match, relevance, snippets, reputation and benchmark. Retry alternate names if needed. Prefer the requested version.
3. Use `query-docs` for one concept at a time. Split distinct topics unless the question is about their interaction.
4. Answer from the retrieved docs. Skip for refactoring, writing scripts from scratch, business logic debugging, code review and general programming concepts.
<!-- context7 -->
