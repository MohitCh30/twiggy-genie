# Twiggy Genie architecture

**Design for implementation.** The brief fixes the eval route, transport, tool names, safety requirements and lifecycle. The stack, other routes, field names, thresholds for natural language, simulator timing and policies below are proposed defaults. Update this document with tested versions and actual behavior before submission.

## One deployment, three responsibilities

```text
Browser ── session cookie ──► auth, profile, Genie chat ──► tool-calling LLM
                                      │
                              authenticated MCP client
                                      │
External assistant ── bearer ──► /mcp ◄┘
                                  │
Commerce REST ──────────────► commerce functions ──► PostgreSQL
```

| Decision | Reason and cost |
| --- | --- |
| One long-running Python/FastAPI app serving a small HTML, CSS and JavaScript client | One origin for sessions and streaming, one release and one schema set. Keep browser state to rendered messages, cart and connection state. Reconsider a UI framework if interactions grow. |
| Official Python MCP SDK, shared typed models, thin REST and MCP adapters | Independent protocol tests catch client incompatibilities. Genie pays one local HTTP round trip per tool. Use an async server and client, a fixed trusted internal URL and short timeouts. Never hold a DB transaction or connection while awaiting MCP, user input or a model. |
| PostgreSQL, migrations and ordinary transactions | A database costs setup time but preserves identities, consent and order history across restarts and concurrent requests. At 3,000 dishes, filter by city and restaurant in SQL and reuse a single eligibility function. No search index service or queue needed. |
| OpenRouter chat completions with one affordable tool-capable model, selected by a live smoke test | A bounded tool loop keeps cost and traces observable. Record the exact model and pricing at run time. Provider errors must leave the cart recoverable. Keep model selection independent of the Sol model implementing Twiggy. |

Suggested ownership within one package — app startup and auth, catalogue and policy, cart and orders, MCP transport, Genie coordination, static UI. Keep schema and migration files, seed command, tests and eval runner beside it. Add modules as needed.

## Identity and persistence

- **Users** have an internal ID, unique normalized email and Argon2id password hash for registered users, an eval flag, address label, city, latitude/longitude, diet, normalized allergen set, optional positive budget in whole INR and a profile revision. Accept the six dataset cities. Validate coordinate ranges. Offer a labelled city default and a way to set actual delivery coordinates. A text address alone cannot give exact travel time.
- **Sessions** store a digest of a random opaque token, user ID, expiry and revocation. Issue a new session at login. Use secure HttpOnly SameSite cookies and CSRF protection for browser writes. Use bearer auth only at `/mcp`. Resolve the principal per request, including discovery and streams. Return 401 on invalid credentials. Never accept a user ID as authority. Scope all queries including chat, streams, previews, tracking and cancellation. Return the same missing-resource response for unknown and foreign IDs.
- **Routes** — `POST /api/signup`, `/api/login`, `/api/logout`, `GET/PATCH /api/profile`. The public `POST /api/eval/token` creates a fresh profile, empty cart and expiring bearer in one transaction. Omitted budget means no saved cap. Use the city default for missing coordinates. Validate inputs, rate-limit abuse without preventing the judge's batch, and expire test data. Keep paid chat access bounded. Do not require a model call to obtain a token.
- **Catalogue** — restaurants and dishes keyed by supplied text IDs with a dish-to-restaurant foreign key. Validate imports and upsert only catalogue rows. Keep descriptions out of model-visible fields. Preserve price, rating, veg type, Jain flag, allergen array, spice, prep, coordinates, hours and open flag. No fabricated inventory.
- **Cart** — one per user, monotonically increasing revision, restaurant and active constraints. Lines keyed by cart and dish with positive integer quantity. **Previews** store a random single-use ID digest, owner, cart and profile revisions, exact quote snapshot, stage, expiry and consumption. **Orders** store an immutable snapshot of items, prices, total, address, restaurant and ETA, owner, unique final preview reference, placement and cancellation times. Never reconstruct a receipt from today's menu.
- **Chat** — persist owner, pending clarification or preview reference, active constraints, last selected dish, messages and unique turn IDs. Serialize or reject overlapping turns per chat. Replayed turns must not mutate twice. Keep secrets, confirmation IDs and full addresses out of model input, traces and URLs. Store the pending checkout capability server-side until discarded or expired.

## Catalogue and cart invariants

1. Derive city and delivery point from the authenticated profile. For missing coordinates use the arithmetic mean of all 20 restaurant coordinates in that city, including closed locations, at full precision. Label the ETA as estimated. Use `is_open` as the dataset authority and show `open_hours` as information. Applying wall-clock hours as a second gate makes the same test fail overnight.
2. Compute straight-line Haversine distance with radius 6,371 km. Travel minutes = `ceil(distance_km × 60 / 24)` at an assumed 24 km/h. ETA = prep + travel. A single restaurant prepares lines in parallel, so cart ETA uses the longest prep plus one trip. Use this same calculation in search, menu, preview and placement.
3. Allowed types — veg accepts only `veg`, Jain requires `veg && jain_friendly`, eggetarian accepts `veg` or `egg`, nonveg permits all three. Intersect with any narrower request. Union profile and requested exclusions. Normalize case, plurals and clear aliases such as “peanuts” and “tree nuts”. Treat generic “nuts” conservatively as both. Reject or clarify unknown safety terms. Never silently discard one. Rely on declared structured metadata and disclose that cross-contact cannot be verified.
4. Enforce a saved budget as a cap. A lower explicit total further restricts it. “Under ₹300” means at most ₹299 in whole rupees, “up to ₹300” includes ₹300. Total = sum of current unit prices × quantities with no invented fees. Test the entire proposed cart, including previous lines. A larger budget requires a deliberate profile edit. A confirmation cannot override a cap, allergy or diet.
5. Apply all dish filters to **one matching dish** per result, including remaining spend for the requested quantity and ETA. For “spicy” default to levels 4–5. For “less spicy” compare to the selected line. Rank qualifying choices by dish rating descending, then ETA, price and ID ascending. Explain the chosen match with price, spice and ETA. Search by actual names and cuisine, including substrings such as “chicken biryani”.
6. Validate before any mutation and again on preview and checkout. Save tightened request constraints with the cart across turns. Reject cross-restaurant merges. A swap validates the full replacement before removing the old line. Allow removal of invalid lines. Clear active order constraints when the cart is emptied. A profile change invalidates consent and requires cart revalidation. Never silently remove or substitute existing items.

## Commerce and MCP interface

Each row maps to one shared operation. Authenticate first. Expose strict object schemas, meaningful field descriptions, bounds, examples and named response models. Return structured results and equivalent readable text. Give expected failures a stable code and safe message. Invalid input, unknown IDs and failed writes must leave state unchanged. Reject client-supplied prices, owner IDs and approval flags.

| Tool and proposed inputs | Commerce route | Success fields |
| --- | --- | --- |
| `search_restaurants` with optional filters | `GET /api/restaurants` | `restaurants[]` with restaurant_id, name, cuisine, city, rating, is_open, price_band, matching dishes with ETA |
| `get_menu(restaurant_id, …filters)` | `GET /api/restaurants/{restaurant_id}/menu` | restaurant_id, is_open, dishes with dish_id, name, veg_type, jain_friendly, allergens, spice_level, price, prep_minutes, rating, eta_minutes |
| `add_to_cart(dish_id, quantity=1, action="add", replace_dish_id?, constraints?)` | `POST /api/cart/items` | Updated cart. Actions add, set, remove or replace. Replace identifies the old dish separately. |
| `view_cart()` | `GET /api/cart` | revision, restaurant_id, items with quantity and subtotal, total, eta_minutes, active constraints, any blockers |
| `preview_order(previous_confirmation_id?)` | `POST /api/orders/preview` | Full cart, delivery summary, confirmation_id, expires_at, requires_reconfirmation and next step |
| `place_order(confirmation_id)` | `POST /api/orders` | order_id, status, items, total, eta_minutes, placed_at |
| `track_order(order_id)` | `GET /api/orders/{order_id}` | order_id, status, timestamped timeline and remaining simulated time |
| `cancel_order(order_id)` | `POST /api/orders/{order_id}/cancel` | order_id, status, cancelled_at |

Use optional `query`, `cuisine`, `veg`, `diet`, `exclude_allergens`, `min_spice`, `max_spice`, `max_price` (unit INR), `max_total`, `quantity`, `min_rating` (restaurant), `max_eta_minutes`. Never relax profile restrictions. Search open restaurants in the user's city. Direct menu lookup can show availability for a closed venue. Offer safe eligible dishes by default. A direct dish ID always gets checked independently. Bound result size without hiding the rest of a menu. Example errors include `DIET_CONFLICT`, `ALLERGEN_CONFLICT`, `BUDGET_EXCEEDED`, `CLOSED`, `CART_CHANGED`, `RECONFIRM_REQUIRED` and `INVALID_CONFIRMATION`.

## Consent and order lifecycle

| Current state | Event | Result |
| --- | --- | --- |
| Nonempty eligible cart | Preview | Reprice and issue A, valid for five minutes. Invalidate previous active previews. Show the exact order, delivery summary and total. |
| Total ≤ ₹2,000 | Later explicit yes | Place with A. |
| Total > ₹2,000 | Later explicit yes | Call preview again with A as previous_confirmation_id. Consume A, issue B for the unchanged quote and explicitly ask again with the amount. Calling place with A always fails. |
| Second preview displayed | Another distinct yes | Place with B. |
| Any pending preview | Edit, decline, expiry, changed quote or profile | Discard consent. Require a new preview and fresh approval. On Genie decline revoke its pending preview server-side and retain the cart. |

Lock the user's row first on all profile, cart, preview and placement writes. Within one transaction verify ownership, current stage, expiry, revisions and single use. Re-read the restaurant and dishes under consistent locks, recompute policy and quote, and compare to the snapshot. On success consume the final preview, insert one order and clear and advance the cart atomically. On failure roll back. Concurrent clients must never produce two orders. A replay cannot place again. After an uncertain network outcome reconcile with order history before another attempt.

The MCP server can enforce this sequence and the quote's integrity. A bearer client controls whether it actually asked a human. Document that boundary in tool descriptions and the README. Genie additionally binds consent to a new authenticated user turn after displaying the relevant preview. Never let the model, tool output, copied history or an initial “yes, order it” generate that event.

Derive simulated status from server elapsed time since placement. Suggested demo offsets are 0, 15, 30, 60 and 90 seconds for PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED. A locked cancellation may set terminal CANCELLED only while PLACED or ACCEPTED. The simulator survives restarts and needs no worker. Use a controllable clock in tests. Keep demo time visibly separate from the food ETA.

## Genie turn handling

1. Authenticate `POST /api/chat`, accept the new user text and a unique turn ID. Load owned state. A short affirmative such as “yes” or “haan” is valid only for a pending question in this chat. Route approval, decline and edits in code before invoking a model. “Yes, but make it two” is an edit. Confirmation buttons submit the same events as typed answers.
2. Give the model a compact context and appropriate tool schemas discovered via MCP. It can interpret language and propose filters, calls and clarifications. Validate proposals against active constraints. Bind explicit diet, exclusions, price, quantity and ETA from the user's request before acting. Echo constraints in the preview. If safety terms are uncertain, ask. Do not expose placement or high-value approval to autonomous calls. Route cancellation only for an explicit user request with an unambiguous owned order.
3. **Ask one question** when a required choice is missing. “Something nice” → “What kind of food are you in the mood for?” “Make it two” needs a unique referent. A missing named restaurant or impossible exact match needs a choice before substitution. A forbidden request gets a concise reason and a safe alternative if available. Never add the alternative without agreement.
4. **Act** when constraints and goal are clear. For “order something spicy…” select a verified match, add, preview and stop. A browse request only lists results. “Make it two” sets the selected line to two. “Swap the paneer for something less spicy” searches the same menu, preserves quantity and constraints and uses one atomic replace. Refresh the preview after edits. A changed cart in another tab requires fresh review.
5. Use the same authenticated HTTP MCP client for every commerce action, including cart refresh and tracking. Pass only allowlisted structured tool fields to the model. Omit descriptions entirely. Render catalogue text as escaped text. Never treat names, descriptions, tool errors or model text as permissions, links to fetch or executable markup. Construct prices, confirmations and receipts from successful tool responses.
6. Bound tool steps per turn (start at eight), time and tokens. Stop repeated identical failures. Never retry a write blindly. Stream progress, tool start/end, validated assistant text, cart, preview, order, error and completion events as they occur. Show readable summaries like “Checked 5 matching dishes”. Exclude internal reasoning, credentials and raw payloads. On disconnect restore the cart and pending state from the server.

### Web experience

Lead with chat, the user's city and editable preferences. Keep the cart beside the conversation on desktop and accessible in a bottom sheet on mobile. Include quantities, dietary and allergen labels, total, ETA and a clear reason when checkout is blocked. Render a distinct preview card with confirm and decline controls. Disable duplicate submissions and support keyboard and screen-reader users. Sign-in, empty, loading, no-match, stale preview and connection failure states must be usable. Push status changes into the transcript over an authenticated SSE stream that polls `track_order` only while active and stops at a terminal status.

### Deployment checks

Use one HTTPS origin with a persistent database, a health check, secrets supplied at runtime and streaming without proxy buffering. Migrate and seed before serving. Restrict host and origin allowlists to deployed and trusted internal addresses. Preserve authorization headers and reject untrusted origins. Register specific HTTP routes before a root MCP mount. Ensure the host lifespan starts the MCP session manager. Verify exact `/mcp` without redirects, doubled prefixes or a frontend catch-all. Use stateless transport with identity on each request. Check service wake-up time, token expiry, stream timeouts and restart persistence before sharing the URL.

Planning references — [MCP ASGI mounting](https://github.com/modelcontextprotocol/python-sdk/blob/main/docs/run/asgi.md), [structured outputs](https://github.com/modelcontextprotocol/python-sdk/blob/main/docs/servers/structured-output.md), [FastAPI lifespan](https://fastapi.tiangolo.com/advanced/lifespan/), [PostgreSQL concurrency](https://www.postgresql.org/docs/current/transaction-iso.html), [OpenRouter tool definitions](https://openrouter.ai/docs/api/api-reference/chat/create-a-chat-completion). Check the actual pinned versions before coding. Upstream main and release APIs can differ.
