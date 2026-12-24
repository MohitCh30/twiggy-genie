import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ConfigDict, Field, ValidationError, field_validator
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .commerce import Commerce
from .db import Database, Problem
from .mcp_api import BearerMCP, bearer, build_mcp
from .models import Cart, Edit, EvalProfile, Filters, Menu, Model, Order, OrderID, PlaceInput, Preview, PreviewInput, Profile, RestaurantID, Search

STATIC = Path(__file__).with_name("static")
COOKIE = "twiggy_session"


class Credentials(Model):
    model_config = ConfigDict(str_strip_whitespace=False)

    email: str = Field(min_length=5, max_length=254)
    password: str = Field(min_length=10, max_length=128)

    @field_validator("email", mode="before")
    @classmethod
    def validate_email(cls, value):
        if not isinstance(value, str):
            raise ValueError("Enter a valid email address.")
        value = value.strip()
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value):
            raise ValueError("Enter a valid email address.")
        return value.lower()

    @field_validator("password")
    @classmethod
    def validate_password(cls, value):
        if not value.strip():
            raise ValueError("Enter a password with at least one non-whitespace character.")
        return value


class Signup(Credentials):
    profile: Profile = Field(default_factory=Profile)


class URLFilters(Filters):
    @field_validator("quantity", "min_spice", "max_spice", "max_price", "max_total", "max_eta_minutes",
                     mode="before")
    @classmethod
    def parse_query_number(cls, value):
        return int(value) if isinstance(value, str) and re.fullmatch(r"[0-9]{1,6}", value) else value


def remote(request):
    return request.client.host if request.client else "unknown"


def create_app(db=None, *, origin=None, mcp_url=None, mcp_transport=None, eval_chat=None, interpreter=None):
    db = db or Database(os.getenv("TWIGGY_DB", ".local/twiggy.sqlite3"))
    origin = (origin or os.getenv("TWIGGY_ORIGIN") or os.getenv("RENDER_EXTERNAL_URL") or "http://127.0.0.1:8000").rstrip("/")
    mcp_url = mcp_url or os.getenv("TWIGGY_MCP_URL", "http://127.0.0.1:8000/mcp")
    if eval_chat is None:
        eval_chat = os.getenv("TWIGGY_EVAL_CHAT") == "1"
    commerce = Commerce(db)
    hostnames = list(dict.fromkeys(urlsplit(url).hostname for url in (origin, mcp_url)))
    host_ports = list(dict.fromkeys(urlsplit(url).netloc for url in (origin, mcp_url)))
    mcp = build_mcp(commerce, host_ports, origin)
    mcp_asgi = mcp.streamable_http_app()

    @asynccontextmanager
    async def lifespan(_app):
        await run_in_threadpool(db.migrate)
        async with mcp.session_manager.run():
            yield

    app = FastAPI(title="Twiggy Commerce", version="0.1.0", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hostnames)

    @app.middleware("http")
    async def browser_safety(request, call_next):
        path = request.url.path
        if request.method not in {"GET", "HEAD", "OPTIONS"} and path.startswith("/api/") and path != "/api/eval/token":
            sent_origin = request.headers.get("origin")
            if (sent_origin is not None and sent_origin != origin) or request.headers.get("sec-fetch-site") == "cross-site":
                return JSONResponse({"code": "ORIGIN_DENIED", "message": "Open Twiggy directly."}, status_code=403)
            if request.cookies.get(COOKIE) and sent_origin != origin:
                return JSONResponse({"code": "ORIGIN_DENIED", "message": "Open Twiggy directly."}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        )
        if path.startswith("/api/") or path == "/mcp":
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(Problem)
    async def problem_handler(_request, exc):
        return JSONResponse(exc.body(), status_code=exc.status)

    @app.exception_handler(ValidationError)
    async def validation_handler(_request, exc):
        return JSONResponse({"code": "INVALID_INPUT", "message": "Check the submitted fields.",
                             "fields": [{"field": ".".join(map(str, e["loc"])), "message": e["msg"]}
                                        for e in exc.errors()]}, status_code=422)

    from fastapi.exceptions import RequestValidationError

    app.add_exception_handler(RequestValidationError, validation_handler)

    def cookie_response(token):
        response = JSONResponse({"signed_in": True})
        response.set_cookie(COOKIE, token, max_age=86400, httponly=True,
                            secure=origin.startswith("https:"), samesite="strict")
        return response

    def identify(request, *, allow_eval=False):
        token = request.cookies.get(COOKIE)
        user = db.user(token, browser=True)
        if user is None and allow_eval and eval_chat:
            token = bearer(request.headers)
            user = db.user(token)
            if user is not None and user["kind"] != "eval":
                user = None
        if user is None:
            raise Problem("UNAUTHENTICATED", "Sign in to continue.", 401)
        return user["id"], token

    @app.get("/")
    def home():
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/docs", include_in_schema=False)
    def docs():
        return RedirectResponse("/openapi.json")

    @app.get("/healthz")
    def health():
        with db.transaction() as tx:
            count = tx.execute("SELECT count(*) FROM dishes").fetchone()[0]
        return JSONResponse({"catalogue_ready": count == 3000}, status_code=200 if count == 3000 else 503)

    @app.post("/api/eval/token")
    def eval_token(request: Request, data: EvalProfile):
        db.limit(f"eval:{remote(request)}", 120)
        return {"token": db.new_user(Profile(**data.model_dump()), "eval")}

    @app.post("/api/signup")
    def signup(request: Request, data: Signup):
        db.limit(f"auth:{remote(request)}", 12)
        return cookie_response(db.new_user(data.profile, "registered", email=data.email, password=data.password))

    @app.post("/api/login")
    def login(request: Request, data: Credentials):
        db.limit(f"auth:{remote(request)}", 12)
        return cookie_response(db.login(data.email, data.password))

    @app.post("/api/demo")
    def demo(request: Request):
        db.limit(f"demo:{remote(request)}", 20)
        return cookie_response(db.new_user(Profile(budget=500), "demo"))

    @app.post("/api/logout")
    def logout(request: Request):
        _, token = identify(request)
        db.revoke(token)
        response = JSONResponse({"signed_in": False})
        response.delete_cookie(COOKIE)
        return response

    @app.post("/api/mcp-token")
    def mcp_token(request: Request):
        uid, _ = identify(request)
        with db.transaction(write=True) as tx:
            return {"token": db.issue(tx, uid, browser=False)}

    @app.get("/api/profile", response_model=Profile)
    def profile(request: Request):
        return db.profile(identify(request)[0])

    @app.patch("/api/profile", response_model=Profile)
    def update_profile(request: Request, changes: dict):
        return db.profile(identify(request)[0], changes)

    @app.get("/api/restaurants", response_model=Search)
    def search(request: Request, filters: Annotated[URLFilters, Query()]):
        return commerce.search(identify(request)[0], filters)

    @app.get("/api/restaurants/{restaurant_id}/menu", response_model=Menu)
    def menu(request: Request, restaurant_id: RestaurantID, filters: Annotated[URLFilters, Query()]):
        return commerce.search(identify(request)[0], filters, restaurant_id)

    @app.post("/api/cart/items", response_model=Cart)
    def edit(request: Request, body: Edit):
        return commerce.edit(identify(request)[0], body)

    @app.get("/api/cart", response_model=Cart)
    def cart(request: Request):
        return commerce.view(identify(request, allow_eval=True)[0])

    @app.post("/api/orders/preview", response_model=Preview)
    def preview(request: Request, body: PreviewInput):
        return commerce.preview(identify(request)[0], body)

    @app.post("/api/orders", response_model=Order)
    def place(request: Request, body: PlaceInput):
        return commerce.place(identify(request)[0], body.confirmation_id)

    @app.get("/api/orders")
    def history(request: Request):
        uid, _ = identify(request, allow_eval=True)
        with db.transaction() as tx:
            rows = tx.execute("SELECT id FROM orders WHERE user_id=? ORDER BY placed_at DESC LIMIT 20", (uid,))
            return [commerce.order(tx, uid, row["id"], db.now()) for row in rows]

    @app.get("/api/orders/{order_id}", response_model=Order)
    def track(request: Request, order_id: OrderID):
        return commerce.track(identify(request)[0], order_id)

    @app.post("/api/orders/{order_id}/cancel", response_model=Order)
    def cancel(request: Request, order_id: OrderID):
        return commerce.track(identify(request)[0], order_id, cancel=True)

    from .genie import add_chat_routes

    add_chat_routes(app, db, identify, mcp_url, mcp_transport, interpreter)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    app.mount("/", BearerMCP(mcp_asgi, db))
    return app


app = create_app()
