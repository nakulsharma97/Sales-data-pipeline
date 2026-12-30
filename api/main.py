"""
Salesight REST API (FastAPI).

Run from the project root:
    uvicorn api.main:app --reload --port 8000

Docs: http://localhost:8000/docs

Auth:
    POST /auth/signup and POST /auth/login return a bearer token.
    Send it as "Authorization: Bearer <token>" for write endpoints.

Read endpoints are public (the demo dashboard is public too). Write endpoints
(POST /etl/run) need a token.
"""

from __future__ import annotations

import hmac
import math
import os
import sys
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated

import numpy as np
import pandas as pd
from fastapi import (
    Depends,
    FastAPI,
    File,
    Header,
    HTTPException,
    Query,
    UploadFile,
    status,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel
from sqlalchemy import inspect, text
from sqlalchemy.exc import SQLAlchemyError

# Allow "uvicorn api.main:app" from the project root without installing.
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import auth  # noqa: E402
from api.security import create_token, verify_token  # noqa: E402
from database.connection import get_mysql_engine  # noqa: E402
from etl.etl_main import load, transform  # noqa: E402
from queries import sales_queries as sq  # noqa: E402
from upload_validation import MAX_FILE_MB, UploadValidationError, validate_upload  # noqa: E402

app = FastAPI(
    title="Salesight API",
    version="1.0.0",
    description="REST access to the sales ETL pipeline and sales dashboard data.",
)

_cors_origins = [
    origin.strip()
    for origin in os.environ.get("CORS_ORIGINS", "*").split(",")
    if origin.strip()
] or ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_methods=["*"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key"],
)

bearer_scheme = HTTPBearer(auto_error=False)

REVOKED_DDL_MYSQL = """
CREATE TABLE IF NOT EXISTS revoked_tokens (
    jti VARCHAR(64) PRIMARY KEY,
    expires_at DATETIME NOT NULL
)
"""
REVOKED_DDL_SQLITE = """
CREATE TABLE IF NOT EXISTS revoked_tokens (
    jti TEXT PRIMARY KEY,
    expires_at DATETIME NOT NULL
)
"""


# ----------------------------------------------------------------- helpers
def get_engine():
    """Database engine dependency (overridden in tests)."""
    try:
        return get_mysql_engine()
    except ConnectionError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc


def _ensure_revoked_table(engine) -> None:
    ddl = REVOKED_DDL_SQLITE if engine.dialect.name == "sqlite" else REVOKED_DDL_MYSQL
    with engine.begin() as conn:
        conn.execute(text(ddl))


def _is_token_revoked(engine, jti: str) -> bool:
    with engine.connect() as conn:
        if not inspect(conn).has_table("revoked_tokens"):
            return False
        row = conn.execute(
            text("SELECT 1 FROM revoked_tokens WHERE jti = :jti"), {"jti": jti}
        ).first()
    return row is not None


def require_api_key(
    x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
) -> None:
    """Writes need the server-side API_KEY header in addition to a user token."""
    expected = os.environ.get("API_KEY", "")
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="API_KEY is not configured on the server.",
        )
    if not x_api_key or not hmac.compare_digest(x_api_key, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid API key.",
        )


def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    engine=Depends(get_engine),
) -> dict:
    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing bearer token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    payload = verify_token(credentials.credentials)
    if payload is None or not payload.get("jti"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        user = auth.get_user_by_id(engine, payload["sub"])
        revoked = _is_token_revoked(engine, payload["jti"])
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Database error: {str(exc).splitlines()[0]}",
        ) from exc
    if user is None or revoked:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return payload


def _parse_date(value: str | None, *, end_of_day: bool = False) -> str | None:
    if value is None or not value.strip():
        return None
    raw = value.strip()
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Invalid date '{raw}'. Use YYYY-MM-DD.",
        ) from exc
    if end_of_day and len(raw) == 10:
        parsed = parsed.replace(hour=23, minute=59, second=59)
    return parsed.strftime("%Y-%m-%d %H:%M:%S")


def _parse_list(value: str | None) -> list[str] | None:
    if not value:
        return None
    items = [part.strip() for part in value.split(",") if part.strip()]
    return items or None


def sales_filters(
    start_date: str | None = Query(None, description="YYYY-MM-DD"),
    end_date: str | None = Query(None, description="YYYY-MM-DD (inclusive)"),
    categories: str | None = Query(None, description="Comma-separated categories"),
    products: str | None = Query(None, description="Comma-separated products"),
    min_total: float | None = Query(None),
    max_total: float | None = Query(None),
) -> dict:
    return {
        "start_date": _parse_date(start_date),
        "end_date": _parse_date(end_date, end_of_day=True),
        "categories": _parse_list(categories),
        "products": _parse_list(products),
        "min_total": min_total,
        "max_total": max_total,
    }


def _read_dataframe(sql, params, engine) -> pd.DataFrame:
    try:
        with engine.connect() as conn:
            return pd.read_sql(sql, con=conn, params=params)
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Database error: {str(exc).splitlines()[0]}",
        ) from exc


def _clean_value(value):
    if value is None:
        return None
    if isinstance(value, (float, np.floating)):
        return None if math.isnan(float(value)) else float(value)
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(value, np.integer):
        return int(value)
    if isinstance(value, np.bool_):
        return bool(value)
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (pd.Timestamp, datetime, date)):
        return value.isoformat()
    return value


def _records(df: pd.DataFrame) -> list[dict]:
    return [
        {key: _clean_value(value) for key, value in row.items()}
        for row in df.to_dict(orient="records")
    ]


# ------------------------------------------------------------------ models
class SignupRequest(BaseModel):
    email: str
    password: str
    full_name: str = ""


class LoginRequest(BaseModel):
    email: str
    password: str


def _token_response(user_id: int, email: str, full_name: str) -> dict:
    return {
        "access_token": create_token(user_id, email),
        "token_type": "bearer",
        "user": {"id": user_id, "email": email, "full_name": full_name},
    }


# ------------------------------------------------------------------ routes
@app.get("/", tags=["meta"])
def root():
    return {
        "name": "Salesight API",
        "version": app.version,
        "docs": "/docs",
    }


@app.get("/health", tags=["meta"])
def health(engine=Depends(get_engine)):
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database is not reachable.",
        ) from exc
    return {"status": "ok", "database": "ok"}


@app.post(
    "/auth/signup",
    status_code=status.HTTP_201_CREATED,
    tags=["auth"],
)
def signup(body: SignupRequest, engine=Depends(get_engine)):
    email = auth.normalize_email(body.email)
    error = auth.validate_signup(email, body.password, body.password, body.full_name)
    if error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error)
    try:
        auth._ensure_users_table(engine)
        if auth.email_exists(engine, email):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An account with this email already exists.",
            )
        user_id = auth.create_user(engine, email, body.password, body.full_name)
    except HTTPException:
        raise
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Database error: {str(exc).splitlines()[0]}",
        ) from exc
    return _token_response(user_id, email, body.full_name.strip())


@app.post("/auth/login", tags=["auth"])
def login(body: LoginRequest, engine=Depends(get_engine)):
    email = auth.normalize_email(body.email)
    error = auth.validate_login(email, body.password)
    if error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error)
    try:
        auth._ensure_users_table(engine)
        user = auth.get_user_by_email(engine, email)
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Database error: {str(exc).splitlines()[0]}",
        ) from exc
    if user is None or not auth.verify_password(body.password, user[2]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )
    return _token_response(user[0], user[1], (user[3] or "").strip())


@app.get("/auth/me", tags=["auth"])
def me(user=Depends(get_current_user)):
    return {"id": user["sub"], "email": user["email"]}


@app.post("/auth/logout", tags=["auth"])
def logout(user=Depends(get_current_user), engine=Depends(get_engine)):
    """Revoke the current token until its expiry time."""
    try:
        _ensure_revoked_table(engine)
        if not _is_token_revoked(engine, user["jti"]):
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO revoked_tokens (jti, expires_at) "
                        "VALUES (:jti, :expires_at)"
                    ),
                    {"jti": user["jti"], "expires_at": user["exp"]},
                )
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Database error: {str(exc).splitlines()[0]}",
        ) from exc
    return {"detail": "Logged out."}


@app.post("/etl/run", tags=["etl"])
def run_etl(
    file: UploadFile = File(...),
    append: bool = Query(False, description="Append rows instead of a full refresh"),
    _user=Depends(get_current_user),
    _api_key=Depends(require_api_key),
    engine=Depends(get_engine),
):
    """Validate a CSV file, clean it with the ETL logic and load it into MySQL."""
    size_limit = int(MAX_FILE_MB * 1024 * 1024)
    raw = file.file.read(size_limit + 1)
    if len(raw) > size_limit:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=f"File is larger than {MAX_FILE_MB} MB.",
        )
    try:
        validated = validate_upload(raw)
        cleaned = transform(validated)
    except UploadValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc

    if cleaned.empty:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="No valid rows remain after cleaning.",
        )

    try:
        rows = load(cleaned, truncate=not append, engine=engine)
    except ConnectionError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Database error: {str(exc).splitlines()[0]}",
        ) from exc

    return {
        "mode": "append" if append else "full_refresh",
        "raw_rows": int(len(validated)),
        "clean_rows": int(len(cleaned)),
        "loaded_rows": int(rows),
    }


@app.get("/sales/kpis", tags=["sales"])
def sales_kpis(filters=Depends(sales_filters), engine=Depends(get_engine)):
    sql, params = sq.get_kpis(**filters)
    df = _read_dataframe(sql, params, engine)
    return _records(df)[0] if not df.empty else {}


@app.get("/sales/revenue-by-product", tags=["sales"])
def revenue_by_product(filters=Depends(sales_filters), engine=Depends(get_engine)):
    sql, params = sq.get_sales_by_product(**filters)
    return _records(_read_dataframe(sql, params, engine))


@app.get("/sales/revenue-by-category", tags=["sales"])
def revenue_by_category(filters=Depends(sales_filters), engine=Depends(get_engine)):
    sql, params = sq.get_sales_by_category(**filters)
    return _records(_read_dataframe(sql, params, engine))


@app.get("/sales/daily-revenue", tags=["sales"])
def daily_revenue(filters=Depends(sales_filters), engine=Depends(get_engine)):
    sql, params = sq.get_revenue_by_date(**filters)
    return _records(_read_dataframe(sql, params, engine))


@app.get("/sales/monthly-revenue", tags=["sales"])
def monthly_revenue(filters=Depends(sales_filters), engine=Depends(get_engine)):
    sql, params = sq.get_revenue_by_month(**filters)
    return _records(_read_dataframe(sql, params, engine))


@app.get("/sales/rows", tags=["sales"])
def sales_rows(
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    filters=Depends(sales_filters),
    engine=Depends(get_engine),
):
    sql, params = sq.get_sales_data_filtered(limit=limit, offset=offset, **filters)
    df = _read_dataframe(sql, params, engine)
    total_sql, total_params = sq.get_total_orders(**filters)
    total_df = _read_dataframe(total_sql, total_params, engine)
    return {
        "limit": limit,
        "offset": offset,
        "count": len(df),
        "total": int(total_df["total_orders"].iloc[0]) if not total_df.empty else 0,
        "rows": _records(df),
    }
