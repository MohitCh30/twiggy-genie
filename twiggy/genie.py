import asyncio
import json
import re
import secrets
from contextlib import asynccontextmanager
from typing import Annotated

import httpx
from fastapi import Request
from fastapi.responses import StreamingResponse
from pydantic import Field
from starlette.concurrency import run_in_threadpool

from .db import Problem, digest, encode
from .language import APPROVALS, DECLINES, Interpreter, normalize
from .mcp_api import connect, invoke
from .models import Model, OrderID

TOOL_LABELS = {
    "view_cart": "Read your cart", "search_restaurants": "Find matching dishes",
    "get_menu": "Check the restaurant menu", "add_to_cart": "Update your cart",
    "preview_order": "Prepare the order preview", "place_order": "Place your simulated order",
    "track_order": "Check order status", "cancel_order": "Cancel your order",
}


class Turn(Model):
    text: str = Field(min_length=1, max_length=1000)
    turn_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{12,80}$")]
    preview_ref: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{22}$")] | None = None


def event(kind, **payload):
    return {"type": kind, **payload}


def sse(payload):
    return "data: " + encode(payload) + "\n\n"


def show_preview(quote):
    return {k: v for k, v in quote.items() if k not in {"confirmation_id", "next_step"}}


def approved_text(text):
    return normalize(text).strip(".!?")


class Genie:
    def __init__(self, db, url, transport, interpreter):
        self.db, self.url, self.transport = db, url, transport
        self.interpreter = interpreter or Interpreter()

    def begin(self, uid, turn):
        with self.db.transaction(write=True) as tx:
            state = tx.execute("SELECT * FROM chats WHERE user_id=?", (uid,)).fetchone()
            if state["active_until"] is not None and state["active_until"] > self.db.now():
                raise Problem("TURN_BUSY", "Wait for the previous request to finish.")
            if not tx.execute("INSERT OR IGNORE INTO turns VALUES (?,?)", (uid, turn.turn_id)).rowcount:
                raise Problem("TURN_REPLAY", "This message was already processed.")
            tx.execute("UPDATE chats SET active_turn=?,active_until=? WHERE user_id=?",
                       (turn.turn_id, self.db.now() + 60, uid))
            return json.loads(state["pending"]) if state["pending"] else None

    def finish(self, uid, turn):
        with self.db.transaction(write=True) as tx:
            tx.execute("UPDATE chats SET active_turn=NULL,active_until=NULL WHERE user_id=? AND active_turn=?",
                       (uid, turn.turn_id))

    def pending(self, uid, value):
        with self.db.transaction(write=True) as tx:
            tx.execute("UPDATE chats SET pending=?,shown_at=? WHERE user_id=?",
                       (encode(value) if value else None, self.db.now() if value else None, uid))

    def revoke_preview(self, uid, pending):
        with self.db.transaction(write=True) as tx:
            if pending:
                tx.execute("DELETE FROM previews WHERE user_id=? AND digest=?", (uid, digest(pending["id"])))
            tx.execute("UPDATE chats SET pending=NULL,shown_at=NULL WHERE user_id=?", (uid,))

    def pending_quote(self, uid):
        with self.db.transaction() as tx:
            row = tx.execute(
                """SELECT chats.pending, previews.digest, previews.quote, previews.expires_at, previews.stage
                FROM chats JOIN previews ON previews.user_id=chats.user_id WHERE chats.user_id=?""", (uid,)
            ).fetchone()
            if row is None or not row["pending"] or row["expires_at"] <= self.db.now():
                return None
            pending = json.loads(row["pending"])
            if digest(pending["id"]) != row["digest"]:
                return None
            quote = json.loads(row["quote"])
            return {**quote, "preview_ref": pending["ref"], "expires_at": row["expires_at"],
                    "requires_reconfirmation": quote["cart"]["total"] > 2000 and row["stage"] == 1}

    def newest_order(self, uid, *, multiple_ok):
        with self.db.transaction() as tx:
            rows = tx.execute("SELECT id FROM orders WHERE user_id=? ORDER BY placed_at DESC LIMIT 2", (uid,)).fetchall()
            return rows[0]["id"] if rows and (multiple_ok or len(rows) == 1) else None

    @asynccontextmanager
    async def tools(self, token):
        async with connect(self.url, token, transport=self.transport) as session:
            yield session

    async def run(self, uid, token, turn):
        pending = await run_in_threadpool(self.begin, uid, turn)
        try:
            async with asyncio.timeout(40), self.tools(token) as session:
                try:
                    async for item in self.process(uid, turn, pending, session):
                        yield item
                except Problem as exc:
                    yield event("error", **exc.body())
        finally:
            await run_in_threadpool(self.finish, uid, turn)

    async def process(self, uid, turn, pending, session):
        text = approved_text(turn.text)
        if text in DECLINES:
            if turn.preview_ref and (pending is None or turn.preview_ref != pending["ref"]):
                yield event("message", text="That preview was replaced or expired.", decision="clarify")
                return
            await run_in_threadpool(self.revoke_preview, uid, pending)
            yield event("message", text="Order declined. Your cart is still here.", decision="declined")
            return

        if text in APPROVALS:
            if pending is None or (turn.preview_ref and turn.preview_ref != pending["ref"]):
                yield event("message", text="There is no matching preview to confirm. Ask to review your cart.",
                            decision="clarify")
                return
            name = "preview_order" if pending["again"] else "place_order"
            args = {"previous_confirmation_id" if pending["again"] else "confirmation_id": pending["id"]}
            yield event("tool", name=name, phase="start", label=TOOL_LABELS[name])
            confirmed = await invoke(session, name, args)
            yield event("tool", name=name, phase="done", label=TOOL_LABELS[name])
            if pending["again"]:
                preview = await self.remember_quote(uid, confirmed)
                yield preview
                yield event("message", text=f"This order totals ₹{confirmed['cart']['total']:,}. Confirm again to place it.",
                            decision="reconfirm")
            else:
                await run_in_threadpool(self.pending, uid, None)
                yield event("order", order=confirmed)
                yield event("message", text="Your simulated order is placed.", decision="placed")
                yield event("tool", name="view_cart", phase="start", label=TOOL_LABELS["view_cart"])
                yield event("cart", cart=await invoke(session, "view_cart"))
                yield event("tool", name="view_cart", phase="done", label=TOOL_LABELS["view_cart"])
            return

        # An edit or a new request cannot borrow approval from the last quote.
        if pending:
            await run_in_threadpool(self.revoke_preview, uid, pending)
        yield event("tool", name="view_cart", phase="start", label=TOOL_LABELS["view_cart"])
        cart = await invoke(session, "view_cart")
        yield event("tool", name="view_cart", phase="done", label=TOOL_LABELS["view_cart"])
        yield event("cart", cart=cart)

        if text in {"review my cart", "review cart", "preview order", "checkout", "check out"}:
            if not cart["items"]:
                yield event("message", text="Your cart is empty. What would you like to order?", decision="clarify")
                return
            async for item in self.preview(uid, session, cart["revision"]):
                yield item
            return

        profile = await run_in_threadpool(self.db.profile, uid)
        if self.interpreter.enabled:
            await run_in_threadpool(self.db.limit, f"provider-user:{uid}", 10)
            await run_in_threadpool(self.db.limit, "provider-daily", 120, 86400)
        plan, usage = await self.interpreter.interpret(turn.text, profile, cart)
        yield event("usage", **usage)
        if plan.intent == "clarify":
            question = (plan.question or "What would you like to order?").split("?")[0].rstrip(".!") + "?"
            yield event("message", text=question, decision="clarify")
            return
        if plan.intent in {"track", "cancel"}:
            target = plan.target or await run_in_threadpool(self.newest_order, uid, multiple_ok=plan.intent == "track")
            if not target or not re.fullmatch(r"[0-9a-f]{32}", target):
                yield event("message", text="Which order should I look up? Paste its order ID.", decision="clarify")
                return
            name = "track_order" if plan.intent == "track" else "cancel_order"
            yield event("tool", name=name, phase="start", label=TOOL_LABELS[name])
            order = await invoke(session, name, {"order_id": target})
            yield event("tool", name=name, phase="done", label=TOOL_LABELS[name])
            yield event("order", order=order)
            yield event("message", text=f"Order status is {order['status'].replace('_', ' ').lower()}.", decision=plan.intent)
            return

        filters = plan.filters.model_dump(exclude_defaults=True)
        constraints = {key: filters[key] for key in ("diet", "exclude_allergens", "max_total", "max_eta_minutes")
                       if key in filters}
        edit = {"constraints": constraints, "expected_revision": cart["revision"]}
        if plan.intent in {"set", "remove", "replace"}:
            lines = [line for line in cart["items"] if not plan.target
                     or normalize(plan.target) in normalize(line["name"]) or plan.target.upper() == line["dish_id"]]
            if len(lines) != 1:
                yield event("message", text="Which item should I change?", decision="clarify")
                return
            line = lines[0]
            edit.update(action=plan.intent, dish_id=line["dish_id"], quantity=plan.filters.quantity)
            if plan.intent == "replace":
                if plan.milder and line["spice_level"] == 0:
                    yield event("message", text="This dish already has the lowest spice level. What would you like instead?",
                                decision="unavailable")
                    return
                filters["quantity"] = line["quantity"]
                if plan.milder:
                    filters["max_spice"] = line["spice_level"] - 1
                    filters.pop("min_spice", None)
                yield event("tool", name="get_menu", phase="start", label=TOOL_LABELS["get_menu"])
                menu = await invoke(session, "get_menu", {"restaurant_id": cart["restaurant_id"], "filters": filters})
                choices = [dish for dish in menu["dishes"] if dish["dish_id"] != line["dish_id"]]
                if plan.milder and plan.target:
                    choices = [dish for dish in choices if normalize(plan.target) not in normalize(dish["name"])]
                cap_options = [x for x in (profile.budget, cart["constraints"]["max_total"], filters.get("max_total"))
                               if x is not None]
                if cap_options:
                    remainder = cart["total"] - line["subtotal"]
                    choices = [dish for dish in choices if remainder + dish["price"] * line["quantity"] <= min(cap_options)]
                yield event("tool", name="get_menu", phase="done", label=f"Found {len(choices)} replacements")
                if not choices or not menu["is_open"]:
                    yield event("message", text="I couldn’t find a replacement that fits. Keep the original or choose another dish?",
                                decision="unavailable")
                    return
                edit.update(dish_id=choices[0]["dish_id"], replace_dish_id=line["dish_id"])
        else:
            dish_query = filters.get("query")
            if plan.restaurant:
                filters["query"] = plan.restaurant
            yield event("tool", name="search_restaurants", phase="start", label=TOOL_LABELS["search_restaurants"])
            menus = (await invoke(session, "search_restaurants", filters))["restaurants"]
            if plan.restaurant:
                menus = [m for m in menus if normalize(plan.restaurant) == normalize(m["name"])]
                if menus and dish_query:
                    yield event("tool", name="get_menu", phase="start", label=TOOL_LABELS["get_menu"])
                    menu = await invoke(session, "get_menu", {"restaurant_id": menus[0]["restaurant_id"],
                                                           "filters": {**filters, "query": dish_query}})
                    caps = [v for v in (profile.budget, cart["constraints"]["max_total"], filters.get("max_total"))
                            if v is not None]
                    menu["dishes"] = [d for d in menu["dishes"] if normalize(dish_query) in normalize(d["name"])
                                      and (not caps or d["price"] * plan.filters.quantity + cart["total"] <= min(caps))]
                    yield event("tool", name="get_menu", phase="done", label=f"Found {len(menu['dishes'])} dishes")
                    menus = [menu] if menu["is_open"] and menu["dishes"] else []
            if cart["restaurant_id"] and plan.intent == "order":
                menus = [m for m in menus if m["restaurant_id"] == cart["restaurant_id"]]
            yield event("tool", name="search_restaurants", phase="done", label=f"Found {len(menus)} matching restaurants")
            if not menus:
                if plan.restaurant:
                    detail = f"I couldn’t find an eligible match for {plan.restaurant} in your city."
                else:
                    detail = "I couldn’t find that with your current city, diet, allergen and budget filters."
                yield event("message", text=f"{detail} Would you like to look for something else?", decision="unavailable")
                return
            menu = menus[0]
            dish = menu["dishes"][0]
            if plan.intent == "browse":
                names = [f"{m['dishes'][0]['name']} from {m['name']} (₹{m['dishes'][0]['price']}, "
                         f"{m['dishes'][0]['eta_minutes']} min)" for m in menus[:3]]
                yield event("message", text="\n".join(names), decision="browse")
                return
            edit.update(dish_id=dish["dish_id"], quantity=plan.filters.quantity)

        yield event("tool", name="add_to_cart", phase="start", label=TOOL_LABELS["add_to_cart"])
        updated = await invoke(session, "add_to_cart", edit)
        yield event("tool", name="add_to_cart", phase="done", label=TOOL_LABELS["add_to_cart"])
        yield event("cart", cart=updated)
        if updated["items"] and not updated["blockers"]:
            async for item in self.preview(uid, session, updated["revision"]):
                yield item
        else:
            text = "Item removed. Review the remaining items before checkout." if updated["items"] else "Your cart is empty."
            yield event("message", text=text, decision="edited")

    async def remember_quote(self, uid, quote):
        pending = {"id": quote["confirmation_id"], "ref": secrets.token_urlsafe(16),
                   "again": quote["requires_reconfirmation"]}
        await run_in_threadpool(self.pending, uid, pending)
        return event("preview", preview={**show_preview(quote), "preview_ref": pending["ref"]})

    async def preview(self, uid, session, revision):
        yield event("tool", name="preview_order", phase="start", label=TOOL_LABELS["preview_order"])
        quote = await invoke(session, "preview_order", {"expected_revision": revision})
        yield event("tool", name="preview_order", phase="done", label=TOOL_LABELS["preview_order"])
        yield await self.remember_quote(uid, quote)
        yield event("message", text=f"Review the ₹{quote['cart']['total']:,} order above. Should I place it?",
                    decision="preview")


def add_chat_routes(app, db, identify, mcp_url, transport, interpreter):
    genie = Genie(db, mcp_url, transport, interpreter)
    stream_headers = {"X-Accel-Buffering": "no", "Cache-Control": "no-store"}

    @app.get("/api/chat/pending")
    def pending(request: Request):
        uid, _ = identify(request, allow_eval=True)
        return {"preview": genie.pending_quote(uid)}

    @app.post("/api/chat")
    async def chat(request: Request, turn: Turn):
        uid, token = await run_in_threadpool(identify, request, allow_eval=True)
        await run_in_threadpool(db.limit, f"chat:{uid}", 35)

        async def events():
            yield sse(event("progress", text="Checking your request"))
            try:
                async for item in genie.run(uid, token, turn):
                    yield sse(item)
            except Problem as exc:
                yield sse(event("error", **exc.body()))
            except (TimeoutError, httpx.HTTPError, ExceptionGroup):
                yield sse(event("error", code="UNAVAILABLE", message="Genie lost the connection. Check your cart or orders before retrying."))
            yield sse(event("done"))

        return StreamingResponse(events(), media_type="text/event-stream", headers=stream_headers)

    @app.get("/api/orders/{order_id}/events")
    async def track_events(request: Request, order_id: OrderID):
        _, token = await run_in_threadpool(identify, request)

        async def updates():
            seen = None
            try:
                async with asyncio.timeout(105), genie.tools(token) as session:
                    while not await request.is_disconnected():
                        order = await invoke(session, "track_order", {"order_id": order_id})
                        if order["status"] != seen:
                            yield sse(event("order", order=order))
                            seen = order["status"]
                        if seen in {"CANCELLED", "DELIVERED"}:
                            break
                        await asyncio.sleep(2)
            except Problem as exc:
                yield sse(event("error", **exc.body()))
            except (TimeoutError, httpx.HTTPError, ExceptionGroup):
                yield sse(event("error", code="UNAVAILABLE", message="Tracking paused. Open your order to try again."))
            yield sse(event("done"))

        return StreamingResponse(updates(), media_type="text/event-stream", headers=stream_headers)
