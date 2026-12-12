"""HTTP API. Every POST requires an Idempotency-Key header; amounts are integer paise.

Authentication is out of scope: the caller is identified by the resource it acts
on (the wallet's owner, the user in the path). Admin endpoints take X-Admin-Id,
which is recorded in the audit log.
"""
import logging
import uuid
from contextlib import asynccontextmanager
from typing import Callable

import psycopg
from fastapi import FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import reconciliation, statement_qa, transfers, wallets
from app.db import close_pool, get_pool
from app.errors import ApiError, not_found
from app.idempotency import parse_key, request_hash, run_idempotent
from app.llm import make_llm

log = logging.getLogger("wallet")

MAX_AMOUNT = 10**13  # paise; keeps sums far from BIGINT overflow


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.llm = make_llm()
    get_pool()
    yield
    close_pool()


app = FastAPI(title="Wallet", lifespan=lifespan)


# ---------------------------------------------------------------- errors ----

@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    request.state.request_id = uuid.uuid4().hex
    response = await call_next(request)
    response.headers["X-Request-Id"] = request.state.request_id
    return response


def _error(request: Request, status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"code": code, "message": message, "request_id": request.state.request_id},
    )


@app.exception_handler(ApiError)
async def api_error_handler(request: Request, exc: ApiError):
    return _error(request, exc.status, exc.code, exc.message)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    first = exc.errors()[0] if exc.errors() else {}
    where = ".".join(str(p) for p in first.get("loc", ()))
    return _error(request, 400, "VALIDATION_ERROR", f"{where}: {first.get('msg', 'invalid request')}")


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request, exc: StarletteHTTPException):
    code = "NOT_FOUND" if exc.status_code == 404 else f"HTTP_{exc.status_code}"
    return _error(request, exc.status_code, code, str(exc.detail))


@app.exception_handler(Exception)
async def unhandled_error_handler(request: Request, exc: Exception):
    log.exception("unhandled error")
    return _error(request, 500, "INTERNAL_ERROR", "Something went wrong")


# ---------------------------------------------------------------- bodies ----

class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class UserIn(StrictModel):
    name: str = Field(min_length=1, max_length=200)
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=320)
    phone: str = Field(pattern=r"^\+?[0-9]{5,19}$")


class WalletIn(StrictModel):
    name: str = Field(min_length=1, max_length=50)


class AmountIn(StrictModel):
    amount: StrictInt = Field(gt=0, le=MAX_AMOUNT)
    note: str | None = Field(default=None, max_length=280)


class TransferIn(AmountIn):
    from_wallet_id: StrictInt
    to_wallet_id: StrictInt


class AskIn(StrictModel):
    question: str = Field(min_length=1, max_length=500)


# --------------------------------------------------------------- helpers ----

def _idempotent(
    request: Request,
    key_header: str | None,
    body: BaseModel | None,
    resolve_user: Callable[[psycopg.Connection], int | None],
    work: Callable[[psycopg.Connection], tuple[int, dict]],
) -> Response:
    key = parse_key(key_header)
    req_hash = request_hash(
        request.method, request.url.path, body.model_dump(mode="json") if body else None
    )
    with get_pool().connection() as conn:
        user_id = resolve_user(conn)
        status, text = run_idempotent(
            conn, user_id=user_id, key=key, req_hash=req_hash,
            request_id=request.state.request_id, work=work,
        )
    return Response(content=text, status_code=status, media_type="application/json")


def _admin(admin_id: str | None) -> str:
    if not admin_id:
        raise ApiError(400, "ADMIN_ID_REQUIRED", "X-Admin-Id header is required on admin endpoints")
    return f"admin:{admin_id}"


def _require_user(conn: psycopg.Connection, user_id: int) -> int:
    if not wallets.user_exists(conn, user_id):
        raise not_found(f"User {user_id}")
    return user_id


# ----------------------------------------------------------------- users ----

@app.post("/users", status_code=201)
def create_user(body: UserIn, request: Request, idempotency_key: str | None = Header(None)):
    return _idempotent(
        request, idempotency_key, body,
        resolve_user=lambda conn: None,  # no user yet: shared NULL scope
        work=lambda conn: (201, wallets.create_user(conn, body.name, body.email, body.phone)),
    )


@app.post("/users/{user_id}/wallets", status_code=201)
def create_wallet(user_id: int, body: WalletIn, request: Request, idempotency_key: str | None = Header(None)):
    return _idempotent(
        request, idempotency_key, body,
        resolve_user=lambda conn: _require_user(conn, user_id),
        work=lambda conn: (201, wallets.create_wallet(conn, user_id, body.name)),
    )


@app.post("/users/{user_id}/statement/ask")
def ask_statement(user_id: int, body: AskIn, request: Request, idempotency_key: str | None = Header(None)):
    llm = request.app.state.llm
    return _idempotent(
        request, idempotency_key, body,
        resolve_user=lambda conn: _require_user(conn, user_id),
        work=lambda conn: (200, statement_qa.answer(conn, llm, user_id, body.question)),
    )


# --------------------------------------------------------------- wallets ----

@app.get("/wallets/{wallet_id}/balance")
def get_balance(wallet_id: int):
    with get_pool().connection() as conn:
        return wallets.balance(conn, wallet_id)


@app.get("/wallets/{wallet_id}/statement")
def get_statement(
    wallet_id: int,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    with get_pool().connection() as conn:
        return wallets.statement(conn, wallet_id, limit, offset)


@app.post("/wallets/{wallet_id}/topup", status_code=201)
def topup(wallet_id: int, body: AmountIn, request: Request, idempotency_key: str | None = Header(None)):
    def work(conn):
        wallet = transfers.get_wallet(conn, wallet_id)
        return 201, transfers.create_transfer(
            conn, transfer_type="topup", src=transfers.system_account(conn, "cash_in"), dst=wallet,
            amount=body.amount, note=body.note, actor=f"user:{wallet.user_id}",
        )

    return _idempotent(
        request, idempotency_key, body,
        resolve_user=lambda conn: transfers.get_wallet(conn, wallet_id).user_id, work=work,
    )


@app.post("/wallets/{wallet_id}/withdraw", status_code=201)
def withdraw(wallet_id: int, body: AmountIn, request: Request, idempotency_key: str | None = Header(None)):
    def work(conn):
        wallet = transfers.get_wallet(conn, wallet_id)
        return 201, transfers.create_transfer(
            conn, transfer_type="withdrawal", src=wallet, dst=transfers.system_account(conn, "cash_out"),
            amount=body.amount, note=body.note, actor=f"user:{wallet.user_id}",
        )

    return _idempotent(
        request, idempotency_key, body,
        resolve_user=lambda conn: transfers.get_wallet(conn, wallet_id).user_id, work=work,
    )


@app.post("/transfers", status_code=201)
def create_transfer(body: TransferIn, request: Request, idempotency_key: str | None = Header(None)):
    def work(conn):
        if body.from_wallet_id == body.to_wallet_id:
            raise ApiError(422, "SAME_WALLET", "Cannot transfer to the same wallet")
        src = transfers.get_wallet(conn, body.from_wallet_id)
        dst = transfers.get_wallet(conn, body.to_wallet_id)
        return 201, transfers.create_transfer(
            conn, transfer_type="p2p", src=src, dst=dst, amount=body.amount, note=body.note,
            actor=f"user:{src.user_id}",
        )

    return _idempotent(
        request, idempotency_key, body,
        resolve_user=lambda conn: transfers.get_wallet(conn, body.from_wallet_id).user_id, work=work,
    )


# ----------------------------------------------------------------- admin ----

@app.post("/admin/transfers/{transfer_id}/release")
def release_transfer(transfer_id: int, request: Request, idempotency_key: str | None = Header(None),
                     x_admin_id: str | None = Header(None)):
    actor = _admin(x_admin_id)
    return _idempotent(
        request, idempotency_key, None, resolve_user=lambda conn: None,
        work=lambda conn: (200, transfers.release_held(conn, transfer_id, actor)),
    )


@app.post("/admin/transfers/{transfer_id}/reject")
def reject_transfer(transfer_id: int, request: Request, idempotency_key: str | None = Header(None),
                    x_admin_id: str | None = Header(None)):
    actor = _admin(x_admin_id)
    return _idempotent(
        request, idempotency_key, None, resolve_user=lambda conn: None,
        work=lambda conn: (200, transfers.reject_held(conn, transfer_id, actor)),
    )


@app.post("/admin/transfers/{transfer_id}/reverse", status_code=201)
def reverse_transfer(transfer_id: int, request: Request, idempotency_key: str | None = Header(None),
                     x_admin_id: str | None = Header(None)):
    actor = _admin(x_admin_id)
    return _idempotent(
        request, idempotency_key, None, resolve_user=lambda conn: None,
        work=lambda conn: (201, transfers.reverse_transfer(conn, transfer_id, actor)),
    )


@app.post("/admin/reconciliation/run")
def run_reconciliation(request: Request, idempotency_key: str | None = Header(None),
                       x_admin_id: str | None = Header(None)):
    _admin(x_admin_id)

    def work(conn):
        try:
            return 200, reconciliation.run_reconciliation()
        except reconciliation.JobAlreadyRunning:
            raise ApiError(409, "JOB_ALREADY_RUNNING", "Reconciliation is already running") from None

    return _idempotent(request, idempotency_key, None, resolve_user=lambda conn: None, work=work)
