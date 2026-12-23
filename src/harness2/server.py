"""The runner-facing API exposes operations on one session capability."""

import json
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.concurrency import run_in_threadpool

from .config import unique_properties
from .schema import Unauthorized
from .store import Conflict, NotFound, Store

MAX_REQUEST_BYTES = 65_536


def require_token(
    credentials: Annotated[
        HTTPAuthorizationCredentials | None, Depends(HTTPBearer(auto_error=False))
    ],
) -> str:
    if credentials is None or len(credentials.credentials) > 512:
        raise HTTPException(
            status_code=401,
            detail="Invalid session capability",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return credentials.credentials


async def read_object(request: Request) -> dict:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_REQUEST_BYTES:
            raise HTTPException(status_code=413, detail="Request is too large")
        body.extend(chunk)
    try:
        value = json.loads(body, object_pairs_hook=unique_properties)
    except (ValueError, RecursionError):
        raise HTTPException(status_code=400, detail="Expected a JSON object") from None
    if not isinstance(value, dict):
        raise HTTPException(status_code=400, detail="Expected a JSON object")
    return value


def create_app(store: Store) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(Unauthorized)
    async def access_denied(_request: Request, _exc: Unauthorized) -> JSONResponse:
        return JSONResponse(
            {"detail": "Invalid session capability"},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )

    @app.exception_handler(Conflict)
    async def conflict(_request: Request, exc: Conflict) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(NotFound)
    async def not_found(_request: Request, exc: NotFound) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(ValueError)
    async def invalid_request(_request: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.get("/healthz")
    def health() -> dict:
        return {"status": "ok"}

    @app.get("/v1/session")
    def inspect(token: Annotated[str, Depends(require_token)]) -> JSONResponse:
        return JSONResponse(store.inspect(token), headers={"Cache-Control": "no-store"})

    @app.post("/v1/session/patch")
    async def propose(
        request: Request, token: Annotated[str, Depends(require_token)]
    ) -> JSONResponse:
        patch = await read_object(request)
        snapshot = await run_in_threadpool(store.propose, token, patch)
        return JSONResponse(snapshot, headers={"Cache-Control": "no-store"})

    @app.post("/v1/session/revert")
    async def revert(
        request: Request, token: Annotated[str, Depends(require_token)]
    ) -> JSONResponse:
        payload = await read_object(request)
        if payload.keys() != {"expected_digest"} or not isinstance(
            payload["expected_digest"], str
        ):
            raise HTTPException(
                status_code=400, detail="Provide an expected_digest string"
            )
        snapshot = await run_in_threadpool(
            store.revert, token, payload["expected_digest"]
        )
        return JSONResponse(snapshot, headers={"Cache-Control": "no-store"})

    return app
