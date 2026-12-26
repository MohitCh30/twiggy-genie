import asyncio
import json
import re
import secrets
from collections import Counter
from contextlib import asynccontextmanager
from typing import Annotated

import httpx
from fastapi import Request
from fastapi.responses import StreamingResponse
from pydantic import Field
from starlette.concurrency import run_in_threadpool

from .commerce import STAGES, lowest
from .db import Problem, digest, encode
from .language import (
    APPROVALS, BUDGET_REPLY, DECLINES, Interpreter, Plan, ingredient_list, local_plan, merge_limits, normalize, order_reference,
)
from .mcp_api import connect, invoke
from .models import DishID, Exclusions, Filters, Model, OrderID, Quote, RestaurantID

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


class BrowseOption(Model):
    restaurant_id: RestaurantID
    dish_id: DishID
    name: str
    price: int


class ChatDraft(Plan):
    # Only the catalogue response can populate these references.
    options: list[BrowseOption] = Field(default_factory=list, max_length=3)
    revision: int | None = None


ORDINALS = {"first": 0, "second": 1, "third": 2, "1": 0, "2": 1, "3": 2}
SELECTION = re.compile(r"(?:(?:order|add|choose|take) )?(?:the )?(first|second|third|[123])(?: one| option)?")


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
            pending = json.loads(state["pending"]) if state["pending"] else None
            draft = ChatDraft.model_validate_json(state["draft"]) if state["draft"] else None
            return pending, draft

    def save_draft(self, uid, plan):
        with self.db.transaction(write=True) as tx:
            tx.execute("UPDATE chats SET draft=? WHERE user_id=?", (plan.model_dump_json() if plan else None, uid))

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

    def usual_basket(self, uid, city, restaurant):
        with self.db.transaction() as tx:
            rows = tx.execute(
                """SELECT id,quote FROM orders WHERE user_id=? AND cancelled_at IS NULL AND placed_at<=?
                   ORDER BY placed_at DESC,rowid DESC LIMIT 20""", (uid, self.db.now() - STAGES[-1][0])
            )
            counts = Counter()
            latest = {}
            for row in rows:
                quote = Quote.model_validate_json(row["quote"])
                cart = quote.cart
                if quote.delivery.city != city or (restaurant and normalize(cart.restaurant_name) != restaurant):
                    continue
                # Quotes have a stable dish ID order. The first occurrence wins frequency ties.
                key = tuple((item.dish_id, item.quantity) for item in cart.items)
                counts[key] += 1
                latest.setdefault(key, (row["id"], cart))
            return latest[max(counts, key=counts.get)] if counts else None

    @asynccontextmanager
    async def tools(self, token):
        async with connect(self.url, token, transport=self.transport) as session:
            yield session

    async def run(self, uid, token, turn):
        pending, draft = await run_in_threadpool(self.begin, uid, turn)
        try:
            async with asyncio.timeout(40), self.tools(token) as session:
                try:
                    async for item in self.process(uid, turn, pending, draft, session):
                        yield item
                except Problem as exc:
                    yield event("error", **exc.body())
        finally:
            await run_in_threadpool(self.finish, uid, turn)

    async def process(self, uid, turn, pending, draft, session):
        text = approved_text(turn.text)
        if text in {"start over", "start a new order", "abandon this request"} or (
            text in DECLINES and draft and not pending and not turn.preview_ref
        ):
            await run_in_threadpool(self.revoke_preview, uid, pending)
            await run_in_threadpool(self.save_draft, uid, None)
            yield event("message", text="Draft cleared. Say “empty cart” to remove any items still in your cart.",
                        decision="declined")
            return
        if text in APPROVALS | DECLINES:
            current = await run_in_threadpool(self.pending_quote, uid)
            if not current or turn.preview_ref != current["preview_ref"]:
                yield event("message", text="Review your current cart to get a fresh preview.", decision="clarify")
                return
        if text in DECLINES:
            await run_in_threadpool(self.revoke_preview, uid, pending)
            yield event("message", text="Order declined. Your cart is still here.", decision="declined")
            return

        if text in APPROVALS:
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

        if text in {"empty cart", "empty my cart", "clear cart", "clear my cart"}:
            if cart["items"]:
                yield event("tool", name="add_to_cart", phase="start", label="Empty your cart")
                cart = await invoke(session, "add_to_cart", {
                    "action": "clear", "dish_id": cart["items"][0]["dish_id"], "expected_revision": cart["revision"],
                })
                yield event("tool", name="add_to_cart", phase="done", label="Emptied your cart")
                yield event("cart", cart=cart)
            await run_in_threadpool(self.save_draft, uid, None)
            yield event("message", text="Your cart is empty.", decision="edited")
            return

        if text in {"review my cart", "review cart", "preview order", "checkout", "check out"}:
            if draft and (draft.awaiting_allergen or draft.awaiting_budget or draft.filters.model_dump(exclude_defaults=True)):
                yield event("message", text="Finish or clear your pending request before checkout. What should I do?",
                            decision="clarify")
                return
            if not cart["items"]:
                yield event("message", text="Your cart is empty. What would you like to order?", decision="clarify")
                return
            async for item in self.preview(uid, session, cart["revision"]):
                yield item
            return

        local = local_plan(turn.text)
        if draft and draft.awaiting_allergen:
            limits = merge_limits(local.filters, draft.filters)
            awaiting_budget = draft.awaiting_budget or local.awaiting_budget
            clarified, unresolved = ingredient_list(text)
            filters = merge_limits(Filters(exclude_allergens=clarified), limits)
            await run_in_threadpool(self.save_draft, uid, Plan(intent="clarify", filters=filters,
                                                               awaiting_allergen=unresolved, awaiting_budget=awaiting_budget))
            if unresolved:
                yield event("message", text="Which ingredients should I exclude? Reply with the ingredient list.",
                            decision="clarify")
                return
            question = "What is your maximum total in rupees?" if awaiting_budget else "What would you like to order?"
            yield event("message", text="I’ll exclude those ingredients. " + question, decision="clarify")
            return
        if draft and draft.awaiting_budget:
            if BUDGET_REPLY.fullmatch(text):
                local = local_plan("budget " + text)
            limits = merge_limits(local.filters, draft.filters)
            if local.filters.max_total is None or local.awaiting_budget or local.awaiting_allergen:
                local = Plan(intent="clarify", filters=limits, unsafe_unknown=True, awaiting_budget=True,
                             awaiting_allergen=local.awaiting_allergen,
                             question="Which ingredients should I exclude?" if local.awaiting_allergen
                             else "What is your maximum total in rupees?")
            elif not (local.filters.query or local.filters.cuisine or local.restaurant):
                local = Plan(intent="clarify", filters=limits, unsafe_unknown=True,
                             question=f"I’ll keep the total within ₹{limits.max_total}. What would you like?")
        choice, _, qualifier = text.partition(",")
        selection = SELECTION.fullmatch(choice.strip())
        option = None
        if selection and not local.unsafe_unknown:
            index = ORDINALS[selection[1]]
            if (not draft or index >= len(draft.options) or draft.revision != cart["revision"]
                    or (qualifier and local_plan(qualifier).filters.query)):
                if draft:
                    local.filters = merge_limits(local.filters, draft.filters)
                await run_in_threadpool(self.save_draft, uid, transaction_draft(local))
                yield event("message", text="Which dish would you like? Please give its name.", decision="clarify")
                return
            option = draft.options[index]
            local = Plan(intent="order", filters=merge_limits(draft.filters, local.filters))
        if draft and draft.intent in {"track", "cancel"} and re.fullmatch(r"(?:order\s+)?[0-9a-f]{32}", text):
            local = draft.model_copy(update={"target": order_reference(text)})
        elif (draft and draft.intent in {"set", "remove", "replace"} and local.intent == "order"
              and local.filters.query and not re.search(r"\b(?:order|get me)\b", text)):
            if draft.intent == "set" and not cart["items"] and draft.revision == cart["revision"]:
                if "quantity" not in local.filters.model_fields_set:
                    local.filters.quantity = draft.filters.quantity
            else:
                local = draft.model_copy(update={"target": local.filters.query,
                                                 "filters": merge_limits(draft.filters, local.filters)})
        if draft:
            local = local.model_copy(update={"filters": merge_limits(local.filters, draft.filters)})
        if local.filters.model_dump(include=set(Exclusions.model_fields), exclude_defaults=True) or local.awaiting_allergen:
            await run_in_threadpool(self.save_draft, uid, transaction_draft(local))
        profile = await run_in_threadpool(self.db.profile, uid)
        if not option and self.interpreter.uses_provider(local):
            await run_in_threadpool(self.db.limit, f"provider-user:{uid}", 10)
            await run_in_threadpool(self.db.limit, "provider-daily", 120, 86400)
        plan, usage = await self.interpreter.interpret(turn.text, profile, cart, local=local, use_provider=not option)
        yield event("usage", **usage)
        ordering_draft = transaction_draft(plan)
        if plan.intent == "clarify":
            continuation = ordering_draft
            if draft and draft.intent in {"set", "remove", "replace", "track", "cancel"} and not (
                plan.awaiting_allergen or plan.awaiting_budget
            ):
                continuation = draft.model_copy(update={"filters": merge_limits(draft.filters, plan.filters)})
            await run_in_threadpool(self.save_draft, uid, continuation)
            question = (plan.question or "What would you like to order?").split("?")[0].rstrip(".!") + "?"
            yield event("message", text=question, decision="clarify")
            return
        if plan.intent in {"track", "cancel"}:
            target = plan.target or await run_in_threadpool(self.newest_order, uid, multiple_ok=plan.intent == "track")
            if not target or not re.fullmatch(r"[0-9a-f]{32}", target):
                await run_in_threadpool(self.save_draft, uid, plan)
                yield event("message", text="Which order should I look up? Paste its order ID.", decision="clarify")
                return
            name = "track_order" if plan.intent == "track" else "cancel_order"
            yield event("tool", name=name, phase="start", label=TOOL_LABELS[name])
            order = await invoke(session, name, {"order_id": target})
            if draft and draft.intent in {"track", "cancel"}:
                await run_in_threadpool(self.save_draft, uid, None)
            yield event("tool", name=name, phase="done", label=TOOL_LABELS[name])
            yield event("order", order=order)
            yield event("message", text=f"Order status is {order['status'].replace('_', ' ').lower()}.", decision=plan.intent)
            return

        filters = plan.filters.model_dump(exclude_defaults=True)
        constraints = ordering_draft.filters.model_dump(include=set(Exclusions.model_fields), exclude_defaults=True)
        edit = {"constraints": constraints, "expected_revision": cart["revision"]}
        if plan.intent in {"usual", "show_usual"}:
            if cart["items"]:
                yield event("message", text="Your cart already has items. Would you like to review it or say “empty cart”?",
                            decision="clarify")
                return
            remembered = await run_in_threadpool(self.usual_basket, uid, profile.city, plan.restaurant)
            if not remembered:
                yield event("message", text="I couldn’t find a matching delivery here. What would you like to order?",
                            decision="clarify")
                return
            source_id, previous = remembered
            yield event("tool", name="get_menu", phase="start", label="Check your usual against today’s menu")
            menu = await invoke(session, "get_menu", {"restaurant_id": previous.restaurant_id, "filters": filters})
            yield event("tool", name="get_menu", phase="done", label="Checked today’s menu")
            dishes = {d["dish_id"]: d for d in menu["dishes"]}
            available = menu["is_open"] and all(
                dishes.get(i.dish_id, {}).get("name") == i.name for i in previous.items
            )
            cap = lowest(profile.budget, plan.filters.max_total)
            total = sum(dishes[i.dish_id]["price"] * i.quantity for i in previous.items) if available else 0
            if not available or (cap is not None and total > cap):
                await run_in_threadpool(self.save_draft, uid, ordering_draft)
                yield event("message", text="Your usual doesn’t fit today’s menu or limits. What else would you like?",
                            decision="unavailable")
                return
            if plan.intent == "show_usual":
                items = ", ".join(f"{i.quantity} × {i.name}" for i in previous.items)
                scope = f" from {menu['name']}" if plan.restaurant else ""
                yield event("message", text=f"Your usual from {menu['name']} is {items}. Today’s total is ₹{total:,}. "
                            f"Say “order my usual{scope}” for a preview.", decision="browse")
                return
            first = previous.items[0]
            edit.update(action="repeat", repeat_order_id=source_id, dish_id=first.dish_id, quantity=first.quantity)
        elif option:
            yield event("tool", name="get_menu", phase="start", label=TOOL_LABELS["get_menu"])
            try:
                menu = await invoke(session, "get_menu", {"restaurant_id": option.restaurant_id, "filters": filters})
            except Problem as exc:
                if exc.code != "NOT_FOUND":
                    raise
                menu = None
            current = menu and menu["is_open"] and any(
                d["dish_id"] == option.dish_id and d["name"] == option.name and d["price"] == option.price
                for d in menu["dishes"]
            )
            yield event("tool", name="get_menu", phase="done", label="Checked your selection")
            if not current or cart["restaurant_id"] not in (None, option.restaurant_id):
                await run_in_threadpool(self.save_draft, uid, ordering_draft)
                yield event("message", text="That option is no longer available for this cart. Show fresh options?",
                            decision="clarify")
                return
            edit.update(dish_id=option.dish_id, quantity=plan.filters.quantity)
        elif plan.intent in {"set", "remove", "replace"}:
            lines = [line for line in cart["items"] if not plan.target
                     or normalize(plan.target) in normalize(line["name"]) or plan.target.upper() == line["dish_id"]]
            if len(lines) != 1:
                if plan.intent == "set" and not cart["items"]:
                    await run_in_threadpool(self.save_draft, uid, ChatDraft(
                        intent="set", filters=plan.filters, revision=cart["revision"],
                    ))
                elif cart["items"]:
                    await run_in_threadpool(self.save_draft, uid, plan)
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
                if filters.get("query"):
                    filters["dish_only"] = True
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
                    await run_in_threadpool(self.save_draft, uid, ordering_draft)
                    yield event("message", text="I couldn’t find a replacement that fits. Keep the original or choose another dish?",
                                decision="unavailable")
                    return
                edit.update(dish_id=choices[0]["dish_id"], replace_dish_id=line["dish_id"])
        else:
            dish_query = filters.get("query")
            if plan.restaurant:
                filters["query"] = plan.restaurant
                filters.pop("dish_only", None)
            elif dish_query:
                filters["dish_only"] = True
            yield event("tool", name="search_restaurants", phase="start", label=TOOL_LABELS["search_restaurants"])
            found = await invoke(session, "search_restaurants", filters)
            menus = found["restaurants"]
            if plan.restaurant:
                menus = [m for m in menus if normalize(plan.restaurant) == normalize(m["name"])]
                if menus and dish_query:
                    yield event("tool", name="get_menu", phase="start", label=TOOL_LABELS["get_menu"])
                    menu = await invoke(session, "get_menu", {"restaurant_id": menus[0]["restaurant_id"],
                                                           "filters": {**filters, "query": dish_query, "dish_only": True}})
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
                await run_in_threadpool(self.save_draft, uid, ordering_draft)
                if found["allergen_conflict"]:
                    detail = "A matching dish contains an ingredient you've excluded. I left it out of your cart."
                    yield event("denial", code="ALLERGEN_CONFLICT")
                elif plan.restaurant:
                    detail = f"I couldn’t find an eligible match for {plan.restaurant} in your city."
                else:
                    detail = "I couldn’t find that with your current city, diet, allergen and budget filters."
                yield event("message", text=f"{detail} Would you like to look for something else?", decision="unavailable")
                return
            menu = menus[0]
            dish = menu["dishes"][0]
            if plan.intent == "browse":
                options = [
                    BrowseOption(restaurant_id=m["restaurant_id"], dish_id=d["dish_id"], name=d["name"], price=d["price"])
                    for m in menus[:3] for d in m["dishes"][:1]
                ]
                await run_in_threadpool(self.save_draft, uid, ChatDraft(
                    intent="browse", filters=plan.filters, options=options, revision=cart["revision"],
                ))
                names = [f"{m['dishes'][0]['name']} from {m['name']} (₹{m['dishes'][0]['price']}, "
                         f"{m['dishes'][0]['eta_minutes']} min)" for m in menus[:3]]
                yield event("message", text="\n".join(names), decision="browse")
                return
            edit.update(dish_id=dish["dish_id"], quantity=plan.filters.quantity)

        yield event("tool", name="add_to_cart", phase="start", label=TOOL_LABELS["add_to_cart"])
        await run_in_threadpool(self.save_draft, uid, ordering_draft)
        updated = await invoke(session, "add_to_cart", edit)
        if plan.intent != "remove":
            await run_in_threadpool(self.save_draft, uid, None)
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


def transaction_draft(plan):
    limits = plan.filters.model_dump(include=set(Exclusions.model_fields))
    return Plan(intent="clarify", filters=Filters(**limits), awaiting_allergen=plan.awaiting_allergen,
                awaiting_budget=plan.awaiting_budget)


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
