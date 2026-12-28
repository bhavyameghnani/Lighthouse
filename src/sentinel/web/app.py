"""Local admin UI: a JSON API and static pages, for this Mac only.

There is no login, so the protection is where requests may come from: the server listens on
127.0.0.1, accepts only local host names, and takes changes only from its own pages.
"""

import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from sentinel import goals, portfolio, sectors, store, telegram_bot
from sentinel.config import Settings
from sentinel.ingest import ColumnMap, Export, Holding, UnfamiliarColumns, parse_export
from sentinel.jobs import heartbeat
from sentinel.portfolio import Asset, Sip

log = logging.getLogger(__name__)
MAX_BODY = 2_000_000  # bytes
HEADERS = {
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
    "form-action 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


class AssetForm(BaseModel):
    asset: Asset
    new: bool = False


class Key(BaseModel):
    ticker: str


class SipKey(BaseModel):
    id: int


class Table(BaseModel):
    rows: list[list[str]] = Field(max_length=100)


class Upload(BaseModel):
    name: str = Field(max_length=200)
    text: str
    columns: ColumnMap | None = None  # chosen by the owner when the headers are unfamiliar


class Import(Upload):
    percent: bool
    match: dict[str, str] = {}  # code in the file: code of the asset it updates
    remove: list[str] = []


def _explain(errors: list[Any]) -> str:
    """One readable line. Pydantic's own message repeats the input, which may be an amount."""
    parts = []
    for e in errors:
        field = next((str(x) for x in reversed(e["loc"]) if isinstance(x, str)), "")
        parts.append(f"{field}: {e['msg'].removeprefix('Value error, ')}".removeprefix(": "))
    return "; ".join(parts)


def _same_origin(request: Request) -> bool:
    return request.headers.get("origin") == f"http://{request.headers.get('host')}"


def _parse(settings: Settings, upload: Upload) -> Export:
    if upload.columns:
        if not upload.columns.usable():
            raise ValueError("choose a name or symbol column, and a value or units and price")
        chosen = [upload.columns.model_dump(exclude_none=True)]
        settings = settings.model_copy(update={"csv_columns": chosen})
    return parse_export(settings, upload.name, upload.text.encode())


def _state(settings: Settings) -> dict[str, Any]:
    owned = portfolio.assets(settings)
    summary = portfolio.publish(settings)
    due = heartbeat.admin_items(settings, 35) + heartbeat.sip_items(settings, 35)
    symbols, aliases = settings.prices.symbols, settings.aliases
    return {
        "assets": [
            a.model_dump() | {
                "worth": a.worth(),
                "is_market": Holding.is_market(a.kind),
                "default_symbol": symbols.get(a.ticker, ""),
                "default_aliases": aliases.get(a.ticker, []),
            }
            for a in owned
        ],
        "weights": {h.ticker: h.weight for h in summary.holdings},
        "mode": summary.mode,
        "exposure": sectors.exposure(settings).model_dump(exclude={"companies", "symbols"}),
        "missing": summary.missing,
        "sips": [s.model_dump() for s in portfolio.sips(settings)],
        "watchlist": [w.model_dump() for w in store.watched_stocks(settings)],
        **{key: goals.read_table(settings, key) for key in goals.TABLES},
        "upcoming": [[str(day), item] for item, day in sorted(due, key=lambda x: x[1])],
        "today": store.today(settings),
        "paused": (settings.root / settings.governance.stop_file).exists(),
        "shadow_mode": settings.shadow_mode,
    }


def create_app(settings: Settings) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def guard(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.method not in ("GET", "HEAD"):
            kind = request.headers.get("content-type", "").partition(";")[0]
            size = request.headers.get("content-length", "")
            if not _same_origin(request) or kind != "application/json":
                return JSONResponse({"error": "request refused"}, 403, HEADERS)
            if not size.isdigit() or int(size) > MAX_BODY:
                return JSONResponse({"error": "that file is too large"}, 413, HEADERS)
        response = await call_next(request)
        response.headers.update(HEADERS)
        return response

    # Added last, so it runs first. It stops other sites that point their own name at 127.0.0.1.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.exception_handler(RequestValidationError)
    async def bad_request(_: Request, error: RequestValidationError) -> JSONResponse:
        return JSONResponse({"error": _explain(list(error.errors()))}, 422)

    @app.exception_handler(ValueError)
    async def bad_value(_: Request, error: ValueError) -> JSONResponse:
        text = _explain(list(error.errors())) if isinstance(error, ValidationError) else str(error)
        return JSONResponse({"error": text}, 422)

    @app.exception_handler(UnfamiliarColumns)
    async def choose_columns(_: Request, error: UnfamiliarColumns) -> JSONResponse:
        return JSONResponse(
            {"error": "Choose what each column means.", "headers": error.headers,
             "guess": error.guess}, 422,
        )

    @app.get("/api/state")
    def state() -> dict[str, Any]:
        return _state(settings)

    @app.get("/api/status")
    async def status() -> dict[str, str]:
        return {"text": await telegram_bot.status(settings, [])}

    @app.post("/api/assets")
    def save_asset(form: AssetForm) -> dict[str, Any]:
        asset = form.asset
        if form.new and any(a.ticker == asset.ticker for a in portfolio.assets(settings)):
            raise ValueError(f"{asset.ticker} is already in the list")
        portfolio.save_asset(settings, asset)
        saved = next(a for a in portfolio.assets(settings) if a.ticker == asset.ticker)
        if saved.units is not None and saved.price is None:
            portfolio.refresh(settings, only=asset.ticker)
        return _state(settings)

    @app.post("/api/assets/delete")
    def delete_asset(key: Key) -> dict[str, Any]:
        portfolio.delete_asset(settings, key.ticker)
        return _state(settings)

    @app.post("/api/refresh")
    def refresh() -> dict[str, Any]:
        failed = portfolio.refresh(settings)
        sectors.refresh_profiles(settings)
        return _state(settings) | {"no_price": failed}

    @app.post("/api/sips")
    def save_sip(sip: Sip) -> dict[str, Any]:
        portfolio.save_sip(settings, sip)
        return _state(settings)

    @app.post("/api/sips/delete")
    def delete_sip(key: SipKey) -> dict[str, Any]:
        portfolio.delete_sip(settings, key.id)
        return _state(settings)

    @app.post("/api/watchlist")
    def save_stock(stock: store.WatchedStock) -> dict[str, Any]:
        store.save_watched_stock(settings, stock)
        return _state(settings)

    @app.post("/api/watchlist/delete")
    def delete_stock(key: Key) -> dict[str, Any]:
        store.delete_watched_stock(settings, key.ticker)
        return _state(settings)

    @app.post("/api/tables/{key}")
    def save_table(key: str, table: Table) -> dict[str, Any]:
        if key not in goals.TABLES:
            raise ValueError("unknown table")
        goals.write_table(settings, key, table.rows)
        return _state(settings)

    @app.post("/api/import/preview")
    def preview(upload: Upload) -> dict[str, Any]:
        """Show what an import would do. Nothing is saved, and the file is never stored."""
        export = _parse(settings, upload)
        positions = portfolio.combine(export.positions)
        owned = portfolio.assets(settings)
        return {
            "rows": [p.model_dump() | {"match": portfolio.find_owned(owned, p)} for p in positions],
            "percent": export.looks_like_percent,
        }

    @app.post("/api/import/apply")
    def apply(upload: Import) -> dict[str, Any]:
        positions = _parse(settings, upload).positions
        owned = {a.ticker for a in portfolio.assets(settings)}
        if not owned.issuperset(upload.match.values()):
            raise ValueError("an asset you chose no longer exists; import the file again")
        positions = [
            p.model_copy(update={"ticker": upload.match.get(p.ticker, p.ticker)}) for p in positions
        ]
        portfolio.apply_import(settings, positions, upload.percent, "upload", upload.remove)
        return _state(settings)

    app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True))
    return app


def serve(settings: Settings) -> None:
    import uvicorn

    print(f"Admin UI: http://127.0.0.1:{settings.web.port} (Ctrl-C stops it)")
    uvicorn.run(
        create_app(settings), host="127.0.0.1", port=settings.web.port, log_level="warning",
        access_log=False, proxy_headers=False,
    )
