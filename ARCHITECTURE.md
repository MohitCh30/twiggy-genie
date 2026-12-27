# Twiggy Genie architecture

Twiggy runs as a single FastAPI application. It serves the Genie web UI, the commerce REST API, and a stateless Streamable HTTP MCP server. Genie uses the same authenticated MCP protocol as external assistants.

```mermaid
flowchart LR
    B[Browser] -->|Same-site cookie| G[Genie chat and SSE]
    G -->|Optional structured interpretation| L[OpenRouter, Groq, NVIDIA, or Gemini]
    G -->|HTTP bearer| M["MCP /mcp"]
    E[External MCP client] -->|HTTP bearer| M
    B -->|Profile and account| A[Account API]
    B -->|Cart and orders| R[Commerce REST API]
    M --> C[Shared commerce operations]
    R --> C
    A --> D[(SQLite)]
    C --> D
    G --> D
```

## Data model

| Entity | Identity and ownership | Stored state |
| --- | --- | --- |
| Users | Internal ID, unique normalized email for registered accounts | Argon2id hash, profile, profile revision, account type and demo expiry |
| Sessions | Digest of a random opaque token, foreign key to user | Browser eligibility and expiry. Logout revokes the browser session. |
| Restaurants and dishes | Supplied `Rxxx` and `Dxxxx` IDs, dish-to-restaurant foreign key | Structured catalogue data. Descriptions are excluded from public and model-facing results. |
| Carts | One row per user | Revision, dish ID to quantity map and constraints tightened across turns |
| Previews | One active row per user, unique confirmation digest | Immutable quote, cart and profile revisions, stage and expiry |
| Orders | ID scoped by owner, unique consumed preview digest | Immutable quote, placement time and cancellation time |
| Chats and turns | One active Genie chat per user, unique turn IDs | Pending confirmation and ordering draft are separate. Drafts hold unresolved questions, limits, action, quantity and up to three catalogue choices tied to a cart revision. |

The SQLite schema is versioned and migrated on startup. Foreign keys protect ownership, and every cart, quote and order operation scopes its lookup to the authenticated user. Catalogue rows are inserted or updated from the checksum-verified ZIP. Repeated seeds preserve every source ID and user record.

## Search and shared policy

- Search looks within the delivery city and filters open restaurants. A single dish must satisfy every dish-level condition. Matching dishes are ranked by rating, ETA, price and ID. Menus report the venue's open state. The supplied `is_open` flag is authoritative and `open_hours` is display information.
- ETA uses Haversine distance, an assumed 24 km/h travel speed and the published prep time. With no coordinates it uses the delivery city's restaurant centroid. A multi-line cart adds the longest preparation time to one trip.
- The authenticated profile owns diet, exclusions and budget. Jain requires both veg and the Jain flag. Eggetarian accepts veg and egg. Request constraints can further narrow a profile and the existing cart. The service applies declared allergens, including normalized aliases, and treats unknown allergies as a clarification. Restaurant cross-contact is outside the dataset.
- Add, set and replace check the proposed whole cart before committing. A replace preserves the old quantity and commits in one transaction. A cart uses one restaurant. Removing a line is permitted from a blocked cart. Policy runs again at preview and placement.
- Prices come from menu rows. Integer rupee totals have no extra fees in the simulator. The saved budget caps spend. Each explicit cap can further limit the current cart.
- “Start over” revokes Genie consent and drops the draft. “Empty cart” explicitly removes all lines. The existing `add_to_cart` tool accepts `action="clear"` with an existing dish ID and the revision from `view_cart`. The transaction rejects stale revisions and clears the cart, draft and preview together.

## Confirmation and lifecycle

```mermaid
flowchart TD
    A[Eligible cart] -->|Preview| B[Five-minute quote A]
    B -->|Explicit yes and total at most ₹2,000| D[Place with A]
    B -->|Explicit yes and total above ₹2,000| C[Consume A and present quote B]
    C -->|Another explicit yes| D[Place with B]
    B -->|Edit, decline or expiry| A
    C -->|Edit, decline or expiry| A
    D --> E[PLACED]
    E --> F[ACCEPTED]
    F --> G[PREPARING]
    G --> H[OUT_FOR_DELIVERY]
    H --> I[DELIVERED]
    E --> J[CANCELLED]
    F --> J
```

Preview IDs live in the service because the decision must hold for every client. SQLite uses a write transaction to re-read and verify the active quote, reject a wrong or expired token, enforce the high-value stage, insert the order, consume the preview and clear the cart. Concurrent placements can create at most one order. Profile or cart edits delete old previews. Repricing or closing a venue changes the quote and invalidates consent. The order snapshot preserves the reviewed address and amount even if the profile changes later.

Genie accepts consent only from a later authenticated turn carrying the displayed preview reference. The model receives no confirmation capabilities. An external bearer client must show the preview and ask the user. The server enforces ownership, freshness and the two-stage sequence. Decline with the matching reference revokes the quote and retains the cart.

Order state is a function of the persisted placement time. At 15, 30, 60 and 90 seconds the status advances to ACCEPTED, PREPARING, OUT_FOR_DELIVERY and DELIVERED. Cancellation is a terminal write allowed before preparation. The browser receives changes over SSE until a terminal state. Estimated delivery minutes and demo transition seconds are displayed separately.

## Genie decisions

1. Handle approve, decline and recognized edits in code. Replayed turns and overlapping turns cannot mutate twice. An affirmative with an edit goes down the edit path.
2. Convert text to a proposed intent and bounded filters. The built-in interpreter handles the demo without credentials. If configured, the selected OpenRouter, Groq, NVIDIA or Gemini model makes a structured interpretation call for broader language. An optional Gemini backup can make one more planning call after Groq fails. Deterministically extracted restrictions survive either response. For open-ended orders, catalogue ranking selects the dish and venue within the user's limits.
3. Extract each allergy clause, merge known exclusions by union and keep the tightest price and time limits across turns. “Under” is strict and “max” is inclusive. Ask one question before a write if an ingredient, spending limit, quantity or target is unclear. A quantity can precede the dish name.
   Browse displays up to three catalogue results without editing the cart. For “the first one”, Genie checks the stored cart revision and looks up the displayed dish ID, venue, name and price again under current restrictions. A stale choice prompts clarification. Only the server stores catalogue references in the draft.
4. For a clear order, find a match, update the cart and display the preview with price and ETA. A quantity edit or atomic same-restaurant replacement gets a fresh preview. Stream tool events and structured results from MCP through chat.
5. Keep model calls, credentials, user address and confirmation capabilities server-side. The provider receives the user's newest message, dietary constraints and relevant cart names. It receives no restaurant descriptions or saved delivery address. Escape all catalogue and user text at the DOM boundary.

### Preference memory

Genie reads at most 20 of the signed-in user's latest delivered orders, filters by current city and any named restaurant, and groups identical dish IDs and quantities. The most frequent basket wins. The latest delivery breaks ties. Cancelled and in-progress orders never qualify. The order snapshots already contain the necessary data, so this adds no independent preference store or model call.

“What's my usual?” checks the current menu and returns a read-only answer. “Order my usual” requires an empty cart. Genie verifies every item and the total, then calls `add_to_cart` with `action="repeat"`, `repeat_order_id`, `expected_revision` and the first line's dish ID and quantity. Commerce verifies ownership, delivery and revision, reconstructs all lines from the receipt, and validates the entire basket in one transaction. A failed check leaves no partial additions. A new preview uses today's price, address and ETA. Each approval is fresh.

## Trade-offs

| Decision | Practical consequence |
| --- | --- |
| One service and one database | Configuration and deployment stay small. The internal MCP loop adds a local HTTP hop and an async worker frees the server to handle it. |
| SQLite WAL with `BEGIN IMMEDIATE` | A persistent local volume gives a verifiable single-instance deployment with simple checkout locking. Writes serialize. Move to PostgreSQL and per-user row locking if a deployment needs multiple replicas or a shared managed database. |
| JSON cart and receipt snapshots | Small carts are read and validated together. Order history can preserve exactly what was quoted. Cross-order analytics would need a separate read model. |
| Static responsive web client and SSE | No frontend build or worker queue. The browser uses the same origin. A fresh session restores the cart, pending preview and recent orders. |
| Local interpreter plus provider option | Demo and tests work at zero provider cost. Free-form phrasing is more limited in local mode. The optional provider widens interpretation and retains deterministic checkout. |
| One authenticated simulated order per checkout | No payments, service-area geocoding, courier dispatch or real-world allergy assurance. |

### Limits and next steps

- **Interpretation.** Code handles exact cart operations and consent. The optional model proposes a plan from the latest message and limited cart context. Unfamiliar phrasing and requests combining several edits may need another turn. The optional Groq fallback runs only during planning, with up to two provider calls in a turn. Cart edits, previews and checkout run through the same commerce tools after a plan is selected.
- **Durability.** The free deployment can lose history, including remembered meals. Durable storage with tested restores is the first production requirement. Multiple replicas also need coordinated writes and rate limits. The current single instance has no demonstrated load or failover capacity.
- **Group ordering.** Sharing a bearer would grant access to private data and checkout. A feasible design gives guests expiring, revocable invites to contribute items in a separate draft. Only the owner can accept contributions, preview or place the order. Apply guest and owner restrictions, one restaurant and the shared budget, and invalidate consent on every edit. This needs separate membership, isolation and concurrent-edit tests.

## Required contract

The public eval route is `POST /api/eval/token`. It creates a fresh user on every request and returns `{"token":"..."}`. The exact MCP path is `/mcp`; supply an `Authorization` bearer header. The official SDK exposes input and output schemas for:

| MCP tool | Shared REST operation |
| --- | --- |
| `search_restaurants` | `GET /api/restaurants` |
| `get_menu` | `GET /api/restaurants/{restaurant_id}/menu` |
| `add_to_cart` | `POST /api/cart/items` |
| `view_cart` | `GET /api/cart` |
| `preview_order` | `POST /api/orders/preview` |
| `place_order` | `POST /api/orders` |
| `track_order` | `GET /api/orders/{order_id}` |
| `cancel_order` | `POST /api/orders/{order_id}/cancel` |

The top-level lifespan owns the MCP session manager. The application registers its own routes before the MCP mount. The server validates the host and request origin, including forwarded requests at the public HTTPS origin. See [README.md](README.md) for runtime configuration and the verification status.

## Deployment

The included Dockerfile runs a single service. SQLite lives in the container at `/app/data`. A spin-down, restart, or redeploy can reset accounts and orders. On a fresh instance, startup downloads and verifies the official catalogue. Render supplies the public HTTPS origin through `RENDER_EXTERNAL_URL`. Set `TWIGGY_ORIGIN` explicitly when serving another domain. Keep `TWIGGY_MCP_URL` on the container's localhost.

The [Render Blueprint](render.yaml) selects the free plan and deploys runtime changes on pushes to `main`. For a manually created service, apply the same [build filters](https://render.com/docs/monorepo-support#setting-build-filters) under **Settings → Build & Deploy**. Include `twiggy/**`, `Dockerfile`, `.dockerignore` and `requirements.lock` as four separate paths. Ignore `twiggy/evaluate.py`. Save the filters before switching **Auto-Deploy** to **On Commit**. A README-only, test-only or evaluator-only commit skips a build. A mixed commit containing runtime changes still deploys.

Route HTTPS traffic to port 8000, use `/healthz` for readiness, preserve bearer headers, and disable proxy response buffering for SSE. Verify the browser flow from a fresh private session and the public `/api/eval/token` and `/mcp` flow with MCP Inspector. Record the resulting public URLs in the README.
