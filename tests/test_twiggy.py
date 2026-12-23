import asyncio
import json
import os
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import jsonschema
import pytest

from twiggy.app import create_app
from twiggy.db import Database, read_dataset
from twiggy.evaluate import decode_events, pulse
from twiggy.language import Interpreter, local_plan
from twiggy.mcp_api import connect, invoke

ORIGIN = "http://127.0.0.1:8000"
TOOLS = {"search_restaurants", "get_menu", "add_to_cart", "view_cart", "preview_order",
         "place_order", "track_order", "cancel_order"}


@pytest.fixture(scope="session")
def catalogue():
    dataset = (os.getenv("TWIGGY_DATASET")
               or next(Path(".").glob("179*-twiggy_genie_v1/twiggy_genie_v1"), None)
               or next(Path(".").glob("179*-twiggy_genie_v1.zip"), None))
    return read_dataset(dataset, "restaurants.json", "dishes.json")


@pytest.fixture(scope="session")
def source(tmp_path_factory, catalogue):
    path = tmp_path_factory.mktemp("seed") / "test.sqlite3"
    db = Database(path)
    db.migrate()
    db.seed(*catalogue)
    db.seed(*catalogue)
    with db.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM dishes").fetchone()[0] == 3000
    return path


def test_extracted_dataset_loads_locally_and_verifies_each_file(catalogue, tmp_path, monkeypatch):
    folder = tmp_path / "twiggy_genie_v1"
    folder.mkdir()
    names = ("restaurants.json", "dishes.json")
    for name, contents in zip(names, catalogue):
        (folder / name).write_bytes(contents)

    def unexpected_download(*args, **kwargs):
        pytest.fail("An explicit local folder must never trigger a download.")

    monkeypatch.setattr("twiggy.db.urllib.request.urlopen", unexpected_download)
    assert read_dataset(folder, *names) == catalogue
    assert read_dataset(tmp_path, *names) == catalogue
    (folder / "dishes.json").write_bytes(b"[]")
    with pytest.raises(ValueError, match="dishes.json checksum"):
        read_dataset(folder, *names)


@pytest.fixture
def db(source, tmp_path):
    import shutil

    path = tmp_path / source.name
    shutil.copyfile(source, path)
    return Database(path)


@asynccontextmanager
async def client(db, interpreter=None):
    transport = httpx.ASGITransport(app=None)
    app = create_app(db, mcp_transport=transport, eval_chat=True, interpreter=interpreter or Interpreter(key=""))
    transport.app = app
    ticker = asyncio.create_task(pulse())
    try:
        async with app.router.lifespan_context(app), httpx.AsyncClient(base_url=ORIGIN, transport=transport) as http:
            yield http, transport
    finally:
        ticker.cancel()


async def token(http, *, city="Bengaluru", diet="veg", allergens=(), budget=500):
    reply = await http.post("/api/eval/token", json={
        "city": city, "diet": diet, "allergens": list(allergens), "budget": budget,
    })
    assert reply.status_code == 200, reply.text
    return reply.json()["token"]


def test_render_origin_uses_https_for_browser_and_health(db, monkeypatch):
    origin = "https://twiggy-genie.onrender.com"
    monkeypatch.delenv("TWIGGY_ORIGIN", raising=False)
    monkeypatch.setenv("RENDER_EXTERNAL_URL", origin)

    async def scenario():
        async with client(db) as (http, _):
            assert (await http.get(f"{origin}/healthz")).status_code == 200
            reply = await http.post(f"{origin}/api/demo", headers={"Origin": origin})
            assert reply.status_code == 200
            assert "Secure" in reply.headers["set-cookie"]
            denied = await http.post(f"{origin}/api/demo", headers={"Origin": "https://elsewhere.example"})
            assert denied.status_code == 403

    asyncio.run(scenario())


async def error(session, name, args, code):
    result = await session.call_tool(name, args)
    assert result.isError, result
    assert code in result.content[0].text, result


async def message(http, auth, text, *, turn_id=None, ref=None):
    body = {"text": text, "turn_id": turn_id or uuid.uuid4().hex}
    if ref:
        body["preview_ref"] = ref
    return decode_events(await http.post("/api/chat", headers={"Authorization": f"Bearer {auth}"}, json=body))


def event(events, kind):
    return next((item for item in events if item["type"] == kind), None)


def test_browser_account_and_rest(db):
    async def scenario():
        async with client(db) as (http, _):
            assert (await http.get("/")).status_code == 200
            assert (await http.get("/healthz")).status_code == 200
            assert "text/javascript" in (await http.get("/static/app.js")).headers["content-type"]
            assert (await http.get("/api/cart")).status_code == 401
            login = {"email": "tester@example.test", "password": "test-passphrase-used-only-here"}
            assert (await http.post("/api/signup", json=login)).status_code == 200
            assert (await http.patch("/api/profile", json={"diet": "jain"})).status_code == 403
            updated = await http.patch("/api/profile", headers={"Origin": ORIGIN}, json={
                "address": "Local test", "city": "Pune", "diet": "jain", "allergens": ["Tree nuts"], "budget": 500,
            })
            assert updated.json()["allergens"] == ["tree_nut"], updated.text
            search = await http.get("/api/restaurants?max_total=300&max_eta_minutes=30&quantity=2&veg=true")
            assert search.status_code == 200, search.text
            assert all(d["price"] * 2 <= 300 and d["eta_minutes"] <= 30 for r in search.json()["restaurants"] for d in r["dishes"])
            assert (await http.post("/api/logout", headers={"Origin": ORIGIN})).status_code == 200
            assert (await http.get("/api/profile")).status_code == 401
            assert (await http.post("/api/login", json={**login, "password": "a-wrong-password"})).status_code == 401
            assert (await http.post("/api/login", json=login)).status_code == 200
            assert (await http.get("/api/profile")).json()["address"] == "Local test"
    asyncio.run(scenario())


def test_mcp_protocol_and_isolation(db):
    async def scenario():
        async with client(db) as (http, transport):
            assert (await http.get("/mcp")).status_code == 401
            assert (await http.get("/mcp", headers={"Authorization": "Bearer invalid"})).status_code == 401
            a, b = await token(http), await token(http)
            assert a != b
            split_url = ORIGIN + "/mcp"
            async with connect(split_url, a, transport=transport) as first, connect(split_url, b, transport=transport) as second:
                tools = {t.name: t for t in (await first.list_tools()).tools}
                assert tools.keys() == TOOLS
                assert all(t.inputSchema["type"] == "object" and t.outputSchema["type"] == "object" for t in tools.values())
                menu = await invoke(first, "get_menu", {"restaurant_id": "R001"})
                jsonschema.validate(menu, tools["get_menu"].outputSchema)
                assert menu["restaurant_id"] == "R001" and any(d["dish_id"] == "D0001" for d in menu["dishes"])
                cart = await invoke(first, "add_to_cart", {"dish_id": "D0001"})
                assert cart["total"] == 343
                assert (await invoke(second, "view_cart"))["total"] == 0
                await error(first, "place_order", {}, "confirmation_id")
                preview = await invoke(first, "preview_order")
                await error(second, "place_order", {"confirmation_id": preview["confirmation_id"]}, "INVALID_CONFIRMATION")
                result = await invoke(first, "place_order", {"confirmation_id": preview["confirmation_id"]})
                assert result["status"] == "PLACED"
                jsonschema.validate(result, tools["place_order"].outputSchema)
                await error(first, "place_order", {"confirmation_id": preview["confirmation_id"]}, "INVALID_CONFIRMATION")
                await error(second, "track_order", {"order_id": result["order_id"]}, "NOT_FOUND")
                await error(second, "cancel_order", {"order_id": result["order_id"]}, "NOT_FOUND")
                assert (await invoke(first, "cancel_order", {"order_id": result["order_id"]}))["status"] == "CANCELLED"
            db.revoke(a)
            assert (await http.get("/mcp", headers={"Authorization": "Bearer " + a})).status_code == 401
    asyncio.run(scenario())


def test_policy_and_injected_rows(db):
    async def scenario():
        async with client(db) as (http, transport):
            a = await token(http, allergens=["Peanuts", "Tree nuts"])
            async with connect(ORIGIN + "/mcp", a, transport=transport) as session:
                result = await invoke(session, "search_restaurants", {"max_total": 299, "max_eta_minutes": 30, "min_spice": 4})
                choices = [d for r in result["restaurants"] for d in r["dishes"]]
                assert choices[0]["dish_id"] == "D2114" and choices[0]["eta_minutes"] == 18
                assert {d["dish_id"] for d in choices} == {"D0601", "D0618", "D1815", "D2114", "D2421"}
                for dish, code in (("D0002", "DIET_CONFLICT"), ("D0159", "DIET_CONFLICT"),
                                   ("D0010", "ALLERGEN_CONFLICT"), ("D0003", "ALLERGEN_CONFLICT"), ("D0301", "CLOSED")):
                    await error(session, "add_to_cart", {"dish_id": dish}, code)
                await error(session, "add_to_cart", {"dish_id": "D0001", "quantity": 2}, "BUDGET_EXCEEDED")
                await invoke(session, "add_to_cart", {"dish_id": "D0001"})
                await error(session, "add_to_cart", {"dish_id": "D0001"}, "BUDGET_EXCEEDED")
                assert (await invoke(session, "view_cart"))["total"] == 343
            for city, rid in (("Bengaluru", "R007"), ("Pune", "R023"), ("Pune", "R041")):
                auth = await token(http, city=city, allergens=["peanut"], budget=800)
                async with connect(ORIGIN + "/mcp", auth, transport=transport) as s:
                    menu = await invoke(s, "get_menu", {"restaurant_id": rid})
                    assert menu["is_open"] and "description" not in menu
                    if rid == "R007":
                        assert "D0156" not in {d["dish_id"] for d in menu["dishes"]}
                        await error(s, "add_to_cart", {"dish_id": "D0156"}, "ALLERGEN_CONFLICT")
                    await invoke(s, "add_to_cart", {"dish_id": menu["dishes"][0]["dish_id"]})
                    assert (await invoke(s, "preview_order"))["delivery"]["address"] == city + " demo location"
                    assert (await http.get("/api/orders", headers={"Authorization": "Bearer " + auth})).json() == []
            for diet, allowed, rejected in (("jain", "D0005", "D0001"), ("eggetarian", "D0159", "D0002")):
                auth = await token(http, diet=diet)
                async with connect(ORIGIN + "/mcp", auth, transport=transport) as s:
                    await error(s, "add_to_cart", {"dish_id": rejected}, "DIET_CONFLICT")
                    assert (await invoke(s, "add_to_cart", {"dish_id": allowed}))["items"][0]["dish_id"] == allowed
    asyncio.run(scenario())


def test_checkout_race_revision_expiry_and_clock(db):
    now = [1_800_000_000.0]
    db.now = lambda: now[0]

    async def scenario():
        async with client(db) as (http, transport):
            a = await token(http, budget=1000)
            async with connect(ORIGIN + "/mcp", a, transport=transport) as first, connect(ORIGIN + "/mcp", a, transport=transport) as second:
                await invoke(first, "add_to_cart", {"dish_id": "D0001"})
                preview = await invoke(first, "preview_order")
                await invoke(second, "add_to_cart", {"dish_id": "D0001", "action": "set", "quantity": 2})
                await error(first, "place_order", {"confirmation_id": preview["confirmation_id"]}, "INVALID_CONFIRMATION")
                preview = await invoke(first, "preview_order")
                now[0] += 300
                await error(first, "place_order", {"confirmation_id": preview["confirmation_id"]}, "INVALID_CONFIRMATION")
                preview = await invoke(first, "preview_order")
                with db.transaction(write=True) as tx:
                    tx.execute("UPDATE dishes SET data=json_set(data,'$.price',344) WHERE id='D0001'")
                await error(first, "place_order", {"confirmation_id": preview["confirmation_id"]}, "CART_CHANGED")
                assert (await invoke(first, "view_cart"))["total"] == 688
                preview = await invoke(first, "preview_order")
                args = {"confirmation_id": preview["confirmation_id"]}
                results = await asyncio.gather(first.call_tool("place_order", args), second.call_tool("place_order", args))
                placed = [r.structuredContent for r in results if not r.isError]
                assert len(placed) == 1
                oid = placed[0]["order_id"]
                for ticks, status in [(0, "PLACED"), (15, "ACCEPTED"), (15, "PREPARING"),
                                      (30, "OUT_FOR_DELIVERY"), (30, "DELIVERED")]:
                    now[0] += ticks
                    assert (await invoke(first, "track_order", {"order_id": oid}))["status"] == status
                    if status == "PREPARING":
                        await error(second, "cancel_order", {"order_id": oid}, "CANNOT_CANCEL")
    asyncio.run(scenario())


def test_genie_multiturn_and_approval(db):
    async def scenario():
        async with client(db) as (http, transport):
            a = await token(http, budget=1000)
            open_chat = await message(http, a, "make it two")
            assert event(open_chat, "message")["decision"] == "clarify"
            first = await message(http, a, "Order Kadai Paneer from Dosa Co 25")
            assert event(first, "preview"), first
            first_id = event(first, "preview")["preview"]["preview_ref"]
            changed = await message(http, a, "yes, but make it two")
            assert event(changed, "order") is None
            assert event(changed, "preview")["preview"]["cart"]["total"] == 544
            assert event(await message(http, a, "yes", ref=first_id), "order") is None
            edited = await message(http, a, "swap the paneer for something less spicy")
            chosen = event(edited, "preview")["preview"]["cart"]["items"][0]
            assert chosen["quantity"] == 2 and "paneer" not in chosen["name"].lower()
            assert chosen["spice_level"] < event(first, "preview")["preview"]["cart"]["items"][0]["spice_level"]
            assert event(await message(http, a, "no"), "message")["decision"] == "declined"
            assert event(await message(http, a, "yes"), "order") is None
            assert event(await message(http, a, "review my cart"), "preview")
            assert event(await message(http, a, "yes"), "order")["order"]["status"] == "PLACED"
            assert (await http.get("/api/orders", headers={"Authorization": "Bearer " + a})).json()[0]["items"][0]["quantity"] == 2

            b = await token(http, budget=3000)
            async with connect(ORIGIN + "/mcp", b, transport=transport) as session:
                await invoke(session, "add_to_cart", {"dish_id": "D1354", "quantity": 20})
                exact = await invoke(session, "preview_order")
                assert exact["cart"]["total"] == 2000 and not exact["requires_reconfirmation"]
                await invoke(session, "add_to_cart", {"dish_id": "D1354"})
                expensive = await invoke(session, "preview_order")
                await error(session, "place_order", {"confirmation_id": expensive["confirmation_id"]}, "RECONFIRM_REQUIRED")
            assert event(await message(http, b, "review my cart"), "preview")["preview"]["requires_reconfirmation"]
            turn_id = "unique-threshold-turn"
            assert event(await message(http, b, "yes", turn_id=turn_id), "message")["decision"] == "reconfirm"
            assert event(await message(http, b, "yes", turn_id=turn_id), "order") is None
            assert event(await message(http, b, "yes"), "order")["order"]["total"] == 2100
    asyncio.run(scenario())


def test_language_limits():
    plan = local_plan("₹300 ke andar kuch teekha veg, moongfali nahi, 30 minute mein")
    assert plan.filters.exclude_allergens == ["peanut"] and plan.filters.quantity == 1
    assert plan.filters.max_total == 299 and plan.filters.max_eta_minutes == 30
    assert local_plan("Order something without sesame").unsafe_unknown
    assert local_plan("Order egg fried rice, I'm allergic to eggs").filters.exclude_allergens == ["egg"]
    assert local_plan("Don't cancel my order").intent == "clarify"


@pytest.mark.parametrize(("provider", "provider_url", "model"), [
    ("openrouter", "https://openrouter.ai/api/v1/chat/completions", "scripted"),
    ("groq", "https://api.groq.com/openai/v1/chat/completions", "openai/gpt-oss-20b"),
    ("nvidia", "https://integrate.api.nvidia.com/v1/chat/completions", "nvidia/nemotron-3-ultra-550b-a55b"),
])
def test_scripted_provider_preserves_constraints_and_never_approves(db, monkeypatch, provider, provider_url, model):
    original = httpx.AsyncClient.post
    calls = []
    monkeypatch.setenv("TWIGGY_PROVIDER", provider)
    monkeypatch.setenv("TWIGGY_MODEL", model)
    keys = {name: uuid.uuid4().hex for name in ("openrouter", "groq", "nvidia")}
    for name, key in keys.items():
        monkeypatch.setenv(f"{name.upper()}_API_KEY", key)

    async def provider_stub(self, url, **kwargs):
        if str(url).endswith("/chat/completions"):
            assert url == provider_url
            assert kwargs["headers"]["Authorization"] == "Bearer " + keys[provider]
            assert kwargs["json"]["model"] == model
            assert len(kwargs["json"]["tools"]) == 1
            assert kwargs["json"]["tools"][0]["function"]["name"] == "interpret_request"
            if provider == "nvidia":
                assert kwargs["json"]["tool_choice"] == "required"
                assert kwargs["json"]["chat_template_kwargs"] == {
                    "enable_thinking": True, "force_nonempty_content": True,
                }
                assert kwargs["json"]["max_tokens"] == 2048
            else:
                assert kwargs["json"]["tool_choice"]["function"]["name"] == "interpret_request"
            if provider == "groq":
                assert kwargs["json"]["reasoning_effort"] == "low"
                assert kwargs["json"]["max_completion_tokens"] == 1024
            calls.append(kwargs["json"])
            return httpx.Response(200, request=httpx.Request("POST", url), json={
                "model": "scripted",
                "usage": {"cost": 0, "prompt_tokens": 20, "completion_tokens": 12},
                "choices": [{"message": {"tool_calls": [{"function": {
                    "name": "interpret_request",
                    "arguments": json.dumps({
                        "intent": "order",
                        "restaurant": "Example Kitchen",
                        "filters": {"query": "spicy vegetarian", "veg": False, "quantity": 4, "max_total": 900},
                    }),
                }}]}}],
            })
        return await original(self, url, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "post", provider_stub)

    async def scenario():
        async with client(db, Interpreter()) as (http, _):
            auth = await token(http, diet="nonveg", budget=1000)
            events = await message(http, auth, "Order something spicy under 300 within 30 minutes, no peanuts, vegetarian")
            preview = event(events, "preview")
            assert preview is not None, events
            quote = preview["preview"]
            assert quote["cart"]["total"] < 300 and quote["cart"]["eta_minutes"] <= 30
            assert all(d["veg_type"] == "veg" and "peanut" not in d["allergens"] for d in quote["cart"]["items"])
            assert quote["cart"]["items"][0]["quantity"] == 1
            assert event(events, "order") is None and "confirmation_id" not in quote
            approved = await message(http, auth, "yes")
            assert event(approved, "message")["decision"] == "placed"
            assert len(calls) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize(("provider", "status", "embedded", "expected"), [
    ("openrouter", 401, False, "OPENROUTER_HTTP_401"),
    ("openrouter", 429, False, "OPENROUTER_HTTP_429"),
    ("openrouter", 404, True, "OPENROUTER_HTTP_404"),
    ("openrouter", None, False, "OPENROUTER_CONNECTION"),
    ("groq", 429, False, "GROQ_HTTP_429"),
    ("nvidia", 401, False, "NVIDIA_HTTP_401"),
])
def test_provider_failure_survives_stream_without_exposing_credentials(db, monkeypatch, provider, status, embedded, expected):
    original = httpx.AsyncClient.post
    key = uuid.uuid4().hex
    monkeypatch.setenv("TWIGGY_PROVIDER", provider)

    async def provider_stub(self, url, **kwargs):
        if not url.endswith("/chat/completions"):
            return await original(self, url, **kwargs)
        request = httpx.Request("POST", url, headers=kwargs["headers"])
        if status is None:
            raise httpx.ConnectError("internal-connect-details", request=request)
        upstream = {"code": status, "message": "private-upstream-details"}
        body = {"choices": [{"error": upstream}]} if embedded else {"error": upstream}
        return httpx.Response(200 if embedded else status, request=request, json=body)

    monkeypatch.setattr(httpx.AsyncClient, "post", provider_stub)

    async def scenario():
        async with client(db, Interpreter(key=key, model="scripted")) as (http, _):
            auth = await token(http)
            events = await message(http, auth, "Order something spicy under 300")
            assert event(events, "error")["code"] == expected
            assert event(events, "preview") is None
            assert event(events, "order") is None
            assert events[-1]["type"] == "done"
            assert key not in json.dumps(events)
            assert "private-" not in json.dumps(events)
            assert "internal-connect-details" not in json.dumps(events)

    asyncio.run(scenario())
