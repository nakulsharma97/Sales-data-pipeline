"""
Tests for the REST API (FastAPI), run against SQLite with the app engine
dependency overridden — no MySQL server needed.
"""

import os
import sys

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from api import main as api_main  # noqa: E402

CSV_ONE = (
    "date,product,quantity,price\n"
    "2025-01-01,Coffee,2,3.50\n"
    "2025-01-02,Bread,3,1.20\n"
)
CSV_TWO = (
    "date,product,quantity,price\n"
    "2025-02-01,Tea,4,2.00\n"
)
TEST_API_KEY = "test-api-key"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("API_KEY", TEST_API_KEY)
    monkeypatch.setenv("API_SECRET_KEY", "test-secret-key")
    engine = create_engine(f"sqlite:///{tmp_path / 'api.db'}")

    def override_engine():
        return engine

    api_main.app.dependency_overrides[api_main.get_engine] = override_engine
    try:
        with TestClient(api_main.app) as test_client:
            test_client.engine = engine
            yield test_client
    finally:
        api_main.app.dependency_overrides.clear()


def signup(client, email="api@example.com", password="secret123"):
    response = client.post(
        "/auth/signup",
        json={"email": email, "password": password, "full_name": "API User"},
    )
    assert response.status_code == 201, response.text
    return response.json()["access_token"]


def auth_headers(token):
    return {"Authorization": f"Bearer {token}"}


def upload(client, token, data, append=False, api_key=TEST_API_KEY):
    headers = auth_headers(token)
    if api_key is not None:
        headers["X-API-Key"] = api_key
    return client.post(
        f"/etl/run?append={'true' if append else 'false'}",
        headers=headers,
        files={"file": ("sales.csv", data, "text/csv")},
    )


# -------------------------------------------------------------------- meta
def test_root_and_health(client):
    assert client.get("/").status_code == 200
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok"}


# -------------------------------------------------------------------- auth
def test_signup_login_and_me(client):
    token = signup(client)

    me = client.get("/auth/me", headers=auth_headers(token))
    assert me.status_code == 200
    assert me.json()["email"] == "api@example.com"

    login = client.post(
        "/auth/login", json={"email": "api@example.com", "password": "secret123"}
    )
    assert login.status_code == 200
    assert login.json()["token_type"] == "bearer"

    wrong = client.post(
        "/auth/login", json={"email": "api@example.com", "password": "wrongpass"}
    )
    assert wrong.status_code == 401


def test_signup_duplicate_and_invalid(client):
    signup(client)
    duplicate = client.post(
        "/auth/signup",
        json={"email": "api@example.com", "password": "secret123", "full_name": "API User"},
    )
    assert duplicate.status_code == 409

    invalid = client.post(
        "/auth/signup",
        json={"email": "not-an-email", "password": "123", "full_name": ""},
    )
    assert invalid.status_code == 400


def test_me_rejects_missing_or_bad_token(client):
    assert client.get("/auth/me").status_code == 401
    assert (
        client.get("/auth/me", headers=auth_headers("bad.token")).status_code == 401
    )


def test_email_is_normalized_across_signup_and_login(client):
    response = client.post(
        "/auth/signup",
        json={"email": "Mixed@Example.COM", "password": "secret123", "full_name": "Mix"},
    )
    assert response.status_code == 201
    assert response.json()["user"]["email"] == "mixed@example.com"

    login = client.post(
        "/auth/login", json={"email": "MIXED@EXAMPLE.COM", "password": "secret123"}
    )
    assert login.status_code == 200
    assert login.json()["user"]["email"] == "mixed@example.com"


def test_logout_revokes_token(client):
    token = signup(client)
    assert client.get("/auth/me", headers=auth_headers(token)).status_code == 200

    out = client.post("/auth/logout", headers=auth_headers(token))
    assert out.status_code == 200
    assert client.get("/auth/me", headers=auth_headers(token)).status_code == 401


def test_token_for_deleted_user_is_rejected(client):
    token = signup(client)
    with client.engine.begin() as conn:
        conn.execute(text("DELETE FROM users WHERE email = :e"), {"e": "api@example.com"})
    assert client.get("/auth/me", headers=auth_headers(token)).status_code == 401


# --------------------------------------------------------------------- ETL
def test_etl_run_requires_token(client):
    response = client.post(
        "/etl/run", files={"file": ("sales.csv", CSV_ONE, "text/csv")}
    )
    assert response.status_code == 401


def test_etl_run_requires_api_key(client):
    token = signup(client)
    missing = upload(client, token, CSV_ONE, api_key=None)
    assert missing.status_code == 401
    wrong = upload(client, token, CSV_ONE, api_key="wrong-key")
    assert wrong.status_code == 401
    assert upload(client, token, CSV_ONE).status_code == 200


def test_etl_run_rejects_file_over_limit(client, monkeypatch):
    token = signup(client)
    monkeypatch.setattr(api_main, "MAX_FILE_MB", 0.00001)
    response = upload(client, token, CSV_ONE)
    assert response.status_code == 413


def test_etl_run_full_refresh_then_append(client):
    token = signup(client)

    first = upload(client, token, CSV_ONE)
    assert first.status_code == 200, first.text
    assert first.json() == {
        "mode": "full_refresh",
        "raw_rows": 2,
        "clean_rows": 2,
        "loaded_rows": 2,
    }

    replace = upload(client, token, CSV_TWO, append=False)
    assert replace.status_code == 200
    kpis = client.get("/sales/kpis").json()
    assert kpis["total_orders"] == 1
    assert kpis["total_revenue"] == pytest.approx(8.0)

    added = upload(client, token, CSV_ONE, append=True)
    assert added.status_code == 200
    assert added.json()["mode"] == "append"
    assert client.get("/sales/kpis").json()["total_orders"] == 3


def test_etl_run_rejects_bad_csv(client):
    token = signup(client)
    bad = b"date,product\n2025-01-01,Coffee\n"
    response = upload(client, token, bad)
    assert response.status_code == 422
    assert "Missing required column" in response.json()["detail"]


# ------------------------------------------------------------------- sales
def test_sales_endpoints_and_filters(client):
    token = signup(client)
    assert upload(client, token, CSV_ONE).status_code == 200

    products = client.get("/sales/revenue-by-product").json()
    assert {row["product"] for row in products} == {"Coffee", "Bread"}

    categories = client.get("/sales/revenue-by-category").json()
    assert len(categories) >= 1

    daily = client.get("/sales/daily-revenue").json()
    assert len(daily) == 2

    monthly = client.get("/sales/monthly-revenue").json()
    assert monthly[0]["month"] == "2025-01"

    rows = client.get("/sales/rows?limit=1").json()
    assert rows["count"] == 1
    assert rows["total"] == 2
    assert rows["offset"] == 0
    assert set(rows["rows"][0]) == {"date", "product", "category", "quantity", "price", "total"}

    page2 = client.get("/sales/rows?limit=1&offset=1").json()
    assert page2["count"] == 1
    assert page2["total"] == 2
    assert page2["rows"][0]["product"] != rows["rows"][0]["product"]

    filtered = client.get(
        "/sales/kpis",
        params={"start_date": "2025-01-02", "end_date": "2025-01-02"},
    ).json()
    assert filtered["total_orders"] == 1
    assert filtered["total_revenue"] == pytest.approx(3.6)

    by_category = client.get(
        "/sales/kpis", params={"categories": "Bakery"}
    ).json()
    assert by_category["total_revenue"] == pytest.approx(3.6)

    bad_date = client.get("/sales/kpis", params={"start_date": "01-01-2025"})
    assert bad_date.status_code == 422


def test_cors_preflight_allows_browser_clients(client):
    response = client.options(
        "/sales/kpis",
        headers={
            "Origin": "http://example.com",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert response.status_code == 200
    assert response.headers.get("access-control-allow-origin") == "*"
