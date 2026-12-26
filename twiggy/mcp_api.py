from contextlib import asynccontextmanager
from contextvars import ContextVar

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from .db import Problem
from .models import (
    Budget, Cart, CartAction, ConfirmationID, Diet, DishID, Edit, EtaLimit, Exclusions, Filters, Menu, MinimumRating,
    Order, OrderID, Preview, PreviewInput, Quantity, QueryText, RestaurantID, Search,
    Spice, TotalCap,
)

principal = ContextVar("mcp_principal")


def bearer(headers):
    scheme, _, token = headers.get("authorization", "").partition(" ")
    return token if scheme.lower() == "bearer" and len(token) == 43 else None


class BearerMCP:
    def __init__(self, app, db):
        self.app, self.db = app, db

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            # The host app mounts this after its own routes.
            if scope["path"] != "/mcp":
                await JSONResponse({"code": "NOT_FOUND"}, status_code=404)(scope, receive, send)
                return
            user = await run_in_threadpool(self.db.user, bearer(Headers(scope=scope)))
            if user is None:
                await JSONResponse(
                    {"code": "UNAUTHENTICATED"}, status_code=401, headers={"WWW-Authenticate": "Bearer"}
                )(scope, receive, send)
                return
            state = principal.set(user["id"])
            try:
                await self.app(scope, receive, send)
            finally:
                principal.reset(state)
        else:
            await self.app(scope, receive, send)


class StrictMCP(FastMCP):
    async def list_tools(self):
        tools = await super().list_tools()
        for tool in tools:
            tool.inputSchema = {**tool.inputSchema, "additionalProperties": False}
        return tools

    async def call_tool(self, name, arguments):
        # FastMCP delegates input validation to its generated models.
        tool = next((tool for tool in await self.list_tools() if tool.name == name), None)
        if tool and (extra := arguments.keys() - tool.inputSchema.get("properties", {}).keys()):
            raise ToolError("Unexpected arguments: " + ", ".join(sorted(extra)))
        return await super().call_tool(name, arguments)


def build_mcp(commerce, hosts, origin):
    transport = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=[origin],
    )
    mcp = StrictMCP(
        "Twiggy", instructions="Find safe food in the user's city. Always show the preview and ask for explicit "
        "approval in a later turn. Above ₹2,000 use a second preview and ask again. Orders are simulated.",
        stateless_http=True, json_response=True, transport_security=transport, max_request_body_size=65_536,
    )

    async def call(operation, *args, **kwargs):
        try:
            return await run_in_threadpool(operation, principal.get(), *args, **kwargs)
        except Problem as exc:
            raise ToolError(str(exc)) from None

    @mcp.tool()
    async def search_restaurants(
        query: QueryText | None = None, cuisine: QueryText | None = None, veg: bool | None = None,
        diet: Diet | None = None, exclude_allergens: list[str] | None = None, quantity: Quantity = 1,
        min_spice: Spice | None = None, max_spice: Spice | None = None, max_price: Budget | None = None,
        max_total: TotalCap | None = None, min_rating: MinimumRating | None = None,
        max_eta_minutes: EtaLimit | None = None, dish_only: bool = False,
    ) -> Search:
        """Find open restaurants with matching dishes in your city. Prices are INR and ETA is in minutes.
        max_price is per dish. max_total applies to the resulting cart. Use dish_only to match dish names only.
        Pass request-specific restrictions again in add_to_cart's constraints."""
        filters = Filters(query=query, cuisine=cuisine, veg=veg, diet=diet, exclude_allergens=exclude_allergens or [],
                          quantity=quantity, min_spice=min_spice, max_spice=max_spice, max_price=max_price,
                          max_total=max_total, min_rating=min_rating, max_eta_minutes=max_eta_minutes, dish_only=dish_only)
        return await call(commerce.search, filters)

    @mcp.tool()
    async def get_menu(restaurant_id: RestaurantID, filters: Filters | None = None) -> Menu:
        """Get one restaurant's availability and eligible dishes by its catalogue ID, e.g. R001."""
        return await call(commerce.search, filters or Filters(), restaurant_id)

    @mcp.tool()
    async def add_to_cart(
        dish_id: DishID, quantity: Quantity = 1, action: CartAction = "add",
        replace_dish_id: DishID | None = None, constraints: Exclusions | None = None,
        expected_revision: int | None = None, repeat_order_id: OrderID | None = None,
    ) -> Cart:
        """Add a dish by ID, e.g. D0001. Actions set and remove target an existing line.
        Only on explicit request, clear empties the cart with an existing dish_id and expected_revision.
        repeat restores a delivered basket into an empty cart at current prices. Supply repeat_order_id,
        expected_revision and the first delivered line's dish_id and quantity.
        Supply request-specific limits in constraints, e.g. {"max_total": 300, "exclude_allergens": ["peanut"]}.
        replace uses replace_dish_id as the old dish and preserves its quantity. No order is placed."""
        edit = Edit(dish_id=dish_id, quantity=quantity, action=action, replace_dish_id=replace_dish_id,
                    constraints=constraints, expected_revision=expected_revision, repeat_order_id=repeat_order_id)
        return await call(commerce.edit, edit)

    @mcp.tool()
    async def view_cart() -> Cart:
        """Show the authenticated user's current cart, totals, ETA and checkout blockers."""
        return await call(commerce.view)

    @mcp.tool()
    async def preview_order(
        previous_confirmation_id: ConfirmationID | None = None, expected_revision: int | None = None,
    ) -> Preview:
        """Return a five-minute confirmation ID and an exact quote. Display it and wait for approval.
        If requires_reconfirmation is true, call this again with the previous ID only after approval,
        then display the second preview and wait for a distinct second approval."""
        return await call(commerce.preview, PreviewInput(previous_confirmation_id=previous_confirmation_id,
                                                       expected_revision=expected_revision))

    @mcp.tool()
    async def place_order(confirmation_id: ConfirmationID) -> Order:
        """Place a simulated order after explicit user approval of the latest quote.
        Requires a fresh, owned, unchanged and unused confirmation from preview_order."""
        return await call(commerce.place, confirmation_id)

    @mcp.tool()
    async def track_order(order_id: OrderID) -> Order:
        """Read your order's simulated state and timeline."""
        return await call(commerce.track, order_id)

    @mcp.tool()
    async def cancel_order(order_id: OrderID) -> Order:
        """Cancel your explicitly selected order before preparation starts."""
        return await call(commerce.track, order_id, cancel=True)

    return mcp


@asynccontextmanager
async def connect(url, token, *, transport=None):
    async with httpx.AsyncClient(
        headers={"Authorization": f"Bearer {token}"}, timeout=10, transport=transport, trust_env=False
    ) as http:
        async with streamable_http_client(url, http_client=http) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                yield session


async def invoke(session, name, args=None):
    reply = await session.call_tool(name, args or {})
    if reply.isError:
        message = next((block.text for block in reply.content if block.type == "text"), "")
        # FastMCP may prefix the tool name. Only the service's stable codes reach the UI.
        for line in reversed(message.split(": ")):
            if line.isupper() and line.replace("_", "").isalpha():
                raise Problem(line, message.rsplit(": ", 1)[-1])
        raise Problem("TOOL_ERROR", "The tool could not complete that request.")
    if reply.structuredContent is None:
        raise Problem("TOOL_ERROR", "The tool response was missing structured data.")
    return reply.structuredContent
