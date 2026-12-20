"""The HTTP API (docs/API.md): status, snapshot.png, screen, calibrate, wait, history, mark; and MCP at /mcp
(mcp.py)."""

from __future__ import annotations

import datetime

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from . import mcp
from .waits import WaitError, WaitRequest

MAX_HISTORY = 5000


def error(status: int, code: str, detail: str = "") -> JSONResponse:
    return JSONResponse({"error": code, "detail": detail}, status_code=status)


def _iso(wall: float) -> str:
    return datetime.datetime.fromtimestamp(wall, datetime.UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_region(text: str | None):
    if text is None:
        return None
    parts = text.split(",")
    if len(parts) != 4:
        raise ValueError("region must be top,left,bottom,right")
    return [int(p) for p in parts]


async def _json_body(request: Request):
    try:
        return await request.json()
    except ValueError as e:
        raise WaitError("bad_request", f"the body must be JSON ({e})") from None


def build_app(daemon) -> Starlette:
    async def status(_request: Request):
        return JSONResponse(daemon.status())

    async def snapshot(request: Request):
        q = request.query_params
        try:
            region = _parse_region(q.get("region"))
        except ValueError as e:
            return error(400, "bad_region", f"region must be four integers top,left,bottom,right ({e})")
        try:
            scale = float(q.get("scale", "1"))
            if not 0.1 <= scale <= 1:
                raise ValueError("scale must be between 0.1 and 1")
        except ValueError as e:
            return error(400, "bad_request", str(e))
        overlay = q.get("overlay", "0") in ("1", "true", "yes")
        try:
            got = await run_in_threadpool(daemon.snapshot_png, region, scale, overlay)
        except ValueError as e:  # region outside the grid
            return error(400, "bad_region", str(e))
        if got is None:
            st = daemon.status()["state"]
            code = st if st in ("device_missing", "restarting") else "no_frame"
            return error(503, code, "no frame has arrived from the capture device")
        png, wall, seq = got
        headers = {"X-Screend-Time": _iso(wall), "Cache-Control": "no-store"}
        if seq is not None:
            headers["X-Screend-Seq"] = str(seq)
        return Response(png, media_type="image/png", headers=headers)

    async def screen(request: Request):
        attrs = request.query_params.get("attrs", "0") in ("1", "true", "yes")
        try:
            return JSONResponse(await run_in_threadpool(daemon.screen_json, attrs))
        except LookupError as e:
            code, detail = e.args
            return error(503, code, detail)

    async def calibrate(request: Request):
        try:
            body = await request.json() if await request.body() else {}
            name = body.get("name", "default") if isinstance(body, dict) else None
            if not isinstance(name, str):
                raise ValueError("name must be a string")
        except ValueError as e:
            return error(400, "bad_request", f"body must be JSON like {{\"name\": \"default\"}} ({e})")
        try:
            return JSONResponse(await run_in_threadpool(daemon.calibrate, name))
        except LookupError as e:
            code, detail = e.args if len(e.args) == 2 else ("no_frame", str(e))
            return error(503, code, detail)
        except ValueError as e:   # not the CALIB screen, or a bad name
            return error(422, "not_calibrated", str(e))

    async def wait(request: Request):
        try:
            req = WaitRequest.from_json(await _json_body(request))
        except WaitError as e:
            return error(400, e.code, str(e))
        try:
            return JSONResponse(await run_in_threadpool(daemon.wait, req))
        except WaitError as e:            # the region doesn't fit the screen
            return error(400, e.code, str(e))
        except LookupError as e:
            return error(503, *e.args)

    async def history(request: Request):
        q = request.query_params
        try:
            if "since" not in q:
                raise ValueError("since is required")
            since, limit = int(q["since"]), int(q.get("limit", "500"))
            if not 1 <= limit <= MAX_HISTORY:
                raise ValueError(f"limit must be between 1 and {MAX_HISTORY}")
        except ValueError as e:
            return error(400, "bad_request", str(e))
        attrs = q.get("attrs", "0") in ("1", "true", "yes")
        try:
            return JSONResponse(await run_in_threadpool(daemon.history, since, limit, attrs))
        except LookupError as e:
            return error(503, *e.args)

    async def mark(request: Request):
        try:
            body = await _json_body(request)
            label = body.get("label") if isinstance(body, dict) else None
            if not isinstance(label, str) or not label.strip() or len(label) > 500:
                raise WaitError("bad_request", "label must be a non-empty string of at most 500 characters")
        except WaitError as e:
            return error(400, e.code, str(e))
        try:
            return JSONResponse(await run_in_threadpool(daemon.mark, label))
        except LookupError as e:
            return error(503, *e.args)

    async def not_found(_request: Request, exc: HTTPException):
        if exc.status_code == 405:
            return error(405, "method_not_allowed", str(exc.detail))
        return error(exc.status_code, "not_found" if exc.status_code == 404 else "error", str(exc.detail))

    return Starlette(
        routes=[
            Route("/v1/status", status, methods=["GET"]),
            Route("/v1/snapshot.png", snapshot, methods=["GET"]),
            Route("/v1/screen", screen, methods=["GET"]),
            Route("/v1/calibrate", calibrate, methods=["POST"]),
            Route("/v1/wait", wait, methods=["POST"]),
            Route("/v1/history", history, methods=["GET"]),
            Route("/v1/mark", mark, methods=["POST"]),
            Route("/mcp", mcp.endpoint(daemon), methods=["GET", "POST", "DELETE"]),
        ],
        exception_handlers={HTTPException: not_found},
    )
