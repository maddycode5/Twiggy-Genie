"""Tests for Supabase Auth, JWT verification, profiles, eval tokens, and user isolation."""

from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
from alembic import command
from alembic.config import Config
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm
from sqlalchemy import create_engine, event, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.auth.dependencies import get_supabase_auth_client
from app.auth.ownership import get_owned_or_403, get_owned_or_404, scope_query_to_user
from app.auth.security import (
    AuthError,
    clear_jwks_cache,
    hash_token,
    resolve_authenticated_user,
)
from app.auth.supabase_client import SupabaseAuthClient
from app.core.cities import CITY_CENTROIDS
from app.core.config import REPO_ROOT, Settings, get_settings
from app.db.session import get_db
from app.main import app
from app.models import Cart, Conversation, EvalToken, User

TEST_JWT_SECRET = "test-only-hs256-secret-key-with-plenty-of-length-32+"
TEST_SUPABASE_URL = "https://example-project.supabase.co"
TEST_ANON_KEY = "test-public-anon-key"


def _make_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "supabase_url": TEST_SUPABASE_URL,
        "supabase_anon_key": TEST_ANON_KEY,
        "supabase_jwt_secret": TEST_JWT_SECRET,
        "supabase_jwt_audience": "authenticated",
        "eval_token_expire_minutes": 60,
    }
    base.update(overrides)
    return Settings(**base)


def _mint_hs256_jwt(
    sub: str,
    *,
    email: str | None = "alice@example.com",
    secret: str = TEST_JWT_SECRET,
    aud: str = "authenticated",
    iss: str = f"{TEST_SUPABASE_URL}/auth/v1",
    expires_delta: timedelta = timedelta(hours=1),
) -> str:
    now = datetime.now(UTC)
    payload: dict[str, Any] = {
        "sub": sub,
        "aud": aud,
        "iss": iss,
        "iat": int(now.timestamp()),
        "exp": int((now + expires_delta).timestamp()),
        "role": "authenticated",
    }
    if email is not None:
        payload["email"] = email
    return jwt.encode(payload, secret, algorithm="HS256")


@pytest.fixture
def auth_env(tmp_path: Path) -> Generator[tuple[TestClient, sessionmaker[Session], Settings]]:
    db_file = tmp_path / "auth_test.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    backend_dir = REPO_ROOT / "backend"
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")

    engine: Engine = create_engine(db_url, connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    session_factory = sessionmaker(
        bind=engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )
    settings = _make_settings()

    def _override_get_db() -> Generator[Session]:
        session = session_factory()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_settings] = lambda: settings

    client = TestClient(app)
    try:
        yield client, session_factory, settings
    finally:
        app.dependency_overrides.clear()
        clear_jwks_cache()
        engine.dispose()


def _install_mock_supabase(settings: Settings, handler) -> None:
    transport = httpx.MockTransport(handler)
    app.dependency_overrides[get_supabase_auth_client] = lambda: SupabaseAuthClient(
        settings=settings,
        transport=transport,
    )


def test_eval_token_exact_contract_all_diets_and_isolation(
    auth_env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, session_factory, settings = auth_env
    tokens: list[str] = []
    user_ids: set[str] = set()

    for diet in ("veg", "jain", "eggetarian", "nonveg"):
        resp = client.post(
            "/api/eval/token",
            json={
                "diet": diet,
                "allergens": ["Peanut", "peanut", " DAIRY "],
                "city": "bangalore",  # alias + case-insensitive fallback
                "budget": 500,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert list(body.keys()) == ["token"]
        token = body["token"]
        assert isinstance(token, str) and token.startswith("twg_eval_")
        tokens.append(token)

        # Accepted by both FastAPI and shared resolve_authenticated_user (reused by MCP).
        me_resp = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert me_resp.status_code == 200
        me = me_resp.json()
        assert me["auth_method"] == "eval_token"
        assert me["user"]["is_eval_user"] is True
        assert me["profile"]["diet"] == diet
        assert me["profile"]["allergens"] == ["peanut", "dairy"]
        assert me["profile"]["city"] == "Bengaluru"
        assert me["profile"]["lat"] == CITY_CENTROIDS["bengaluru"].lat
        assert me["profile"]["lng"] == CITY_CENTROIDS["bengaluru"].lng
        assert me["profile"]["default_budget"] == 500
        user_ids.add(me["user"]["id"])

        with session_factory() as db:
            identity = resolve_authenticated_user(token, db, settings)
            assert str(identity.user.id) == me["user"]["id"]
            # Raw bearer token must NEVER be stored in plaintext.
            stored = db.scalars(select(EvalToken)).all()
            assert all(row.token_hash != token for row in stored)
            assert any(row.token_hash == hash_token(token) for row in stored)
            # Isolated empty cart created per eval user.
            cart = db.scalars(select(Cart).where(Cart.user_id == identity.user.id)).one()
            assert cart.version == 1
            assert cart.restaurant_id is None

    # Every call created a unique isolated user and unique token.
    assert len(set(tokens)) == 4
    assert len(user_ids) == 4


def test_eval_token_validation_and_explicit_coords(
    auth_env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, _session_factory, _settings = auth_env

    # Explicit lat/lng override city-centre fallback.
    ok_resp = client.post(
        "/api/eval/token",
        json={
            "diet": "jain",
            "allergens": [],
            "city": "Pune",
            "budget": 750,
            "address_line": "Koregaon Park",
            "lat": 18.5362,
            "lng": 73.8940,
        },
    )
    assert ok_resp.status_code == 200
    token = ok_resp.json()["token"]
    prof = client.get("/api/profile", headers={"Authorization": f"Bearer {token}"}).json()
    assert prof["city"] == "Pune"
    assert prof["lat"] == 18.5362
    assert prof["lng"] == 73.8940
    assert prof["address_line"] == "Koregaon Park"

    # Invalid diet
    assert client.post("/api/eval/token", json={"diet": "vegan", "city": "Pune"}).status_code == 422
    # Unsupported city
    assert (
        client.post("/api/eval/token", json={"diet": "veg", "city": "Atlantis"}).status_code == 422
    )
    # Partial lat/lng pair
    assert (
        client.post(
            "/api/eval/token",
            json={"diet": "veg", "city": "Pune", "lat": 18.5},
        ).status_code
        == 422
    )
    # Caller-supplied user_id rejected
    assert (
        client.post(
            "/api/eval/token",
            json={"diet": "veg", "city": "Pune", "user_id": str(uuid4())},
        ).status_code
        == 422
    )


def test_missing_invalid_revoked_and_expired_eval_tokens(
    auth_env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, session_factory, settings = auth_env

    # Missing header & non-Bearer header
    assert client.get("/api/profile").status_code == 401
    assert client.get("/api/profile", headers={"Authorization": "Basic abc123"}).status_code == 401
    assert (
        client.get("/api/profile", headers={"Authorization": "Bearer twg_eval_forged"}).status_code
        == 401
    )

    # Expired eval token
    expired_token = client.post("/api/eval/token", json={"diet": "veg", "city": "Delhi"}).json()[
        "token"
    ]
    with session_factory() as db:
        row = db.scalars(
            select(EvalToken).where(EvalToken.token_hash == hash_token(expired_token))
        ).one()
        row.expires_at = datetime.now(UTC) - timedelta(seconds=5)
        db.commit()

    exp_resp = client.get("/api/profile", headers={"Authorization": f"Bearer {expired_token}"})
    assert exp_resp.status_code == 401
    assert "expired" in exp_resp.json()["detail"].lower()

    with session_factory() as db:
        with pytest.raises(AuthError) as exc_info:
            resolve_authenticated_user(expired_token, db, settings)
        assert exc_info.value.code == "token_expired"

    # Revoked eval token
    revoked_token = client.post("/api/eval/token", json={"diet": "veg", "city": "Delhi"}).json()[
        "token"
    ]
    with session_factory() as db:
        row = db.scalars(
            select(EvalToken).where(EvalToken.token_hash == hash_token(revoked_token))
        ).one()
        row.revoked_at = datetime.now(UTC)
        db.commit()

    rev_resp = client.get("/api/profile", headers={"Authorization": f"Bearer {revoked_token}"})
    assert rev_resp.status_code == 401
    assert "revoked" in rev_resp.json()["detail"].lower()


def test_supabase_signup_login_and_jwt_verification(
    auth_env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, _session_factory, settings = auth_env
    alice_sub = str(uuid4())
    alice_jwt = _mint_hs256_jwt(alice_sub, email="alice@example.com")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth/v1/signup":
            assert request.headers["apikey"] == TEST_ANON_KEY
            return httpx.Response(
                200,
                json={
                    "access_token": alice_jwt,
                    "refresh_token": "refresh-alice",
                    "expires_in": 3600,
                    "user": {"id": alice_sub, "email": "alice@example.com"},
                },
            )
        if request.url.path == "/auth/v1/token":
            return httpx.Response(
                200,
                json={
                    "access_token": alice_jwt,
                    "refresh_token": "refresh-alice-login",
                    "expires_in": 3600,
                    "user": {"id": alice_sub, "email": "alice@example.com"},
                },
            )
        raise AssertionError(f"Unexpected path: {request.url.path}")

    _install_mock_supabase(settings, handler)

    # Signup creates user + profile with city centroid fallback
    signup_resp = client.post(
        "/api/auth/signup",
        json={
            "email": "Alice@Example.com",
            "password": "strongpassword123",
            "display_name": "Alice",
            "diet": "eggetarian",
            "allergens": ["Shellfish"],
            "city": "Mumbai",
            "address_line": "Bandra West",
            "default_budget": 600,
        },
    )
    assert signup_resp.status_code == 201
    signup_data = signup_resp.json()
    assert signup_data["access_token"] == alice_jwt
    assert signup_data["requires_email_confirmation"] is False
    assert signup_data["profile"]["city"] == "Mumbai"
    assert signup_data["profile"]["lat"] == CITY_CENTROIDS["mumbai"].lat
    assert signup_data["profile"]["diet"] == "eggetarian"
    assert signup_data["profile"]["allergens"] == ["shellfish"]

    # Login returns verified session
    login_resp = client.post(
        "/api/auth/login",
        json={"email": "alice@example.com", "password": "strongpassword123"},
    )
    assert login_resp.status_code == 200
    assert login_resp.json()["refresh_token"] == "refresh-alice-login"

    # Authenticated /me succeeds with valid Supabase HS256 JWT
    me_resp = client.get("/api/auth/me", headers={"Authorization": f"Bearer {alice_jwt}"})
    assert me_resp.status_code == 200
    assert me_resp.json()["auth_method"] == "supabase_jwt"
    assert me_resp.json()["user"]["email"] == "alice@example.com"

    # Invalid JWT variants rejected with 401
    expired_jwt = _mint_hs256_jwt(alice_sub, expires_delta=timedelta(minutes=-1))
    wrong_sig_jwt = _mint_hs256_jwt(alice_sub, secret="completely-wrong-secret-value-123456")
    wrong_aud_jwt = _mint_hs256_jwt(alice_sub, aud="anon")
    wrong_iss_jwt = _mint_hs256_jwt(alice_sub, iss="https://evil.example.com/auth/v1")
    unsigned_jwt = jwt.encode(
        {"sub": alice_sub, "aud": "authenticated", "exp": 9999999999},
        key=None,
        algorithm="none",
    )

    for bad_token in (expired_jwt, wrong_sig_jwt, wrong_aud_jwt, wrong_iss_jwt, unsigned_jwt):
        bad_resp = client.get("/api/auth/me", headers={"Authorization": f"Bearer {bad_token}"})
        assert bad_resp.status_code == 401, (
            f"Expected 401 for bad token, got {bad_resp.status_code}"
        )


def test_supabase_rs256_jwks_verification(
    auth_env: tuple[TestClient, sessionmaker[Session], Settings],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _session_factory, _settings = auth_env
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_jwk = RSAAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    public_jwk["kid"] = "test-kid-1"
    public_jwk["use"] = "sig"
    public_jwk["alg"] = "RS256"

    def _mock_get(url: str, timeout: float = 5.0) -> httpx.Response:
        assert url == f"{TEST_SUPABASE_URL}/auth/v1/.well-known/jwks.json"
        return httpx.Response(200, json={"keys": [public_jwk]}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", _mock_get)
    clear_jwks_cache()

    sub = str(uuid4())
    now = datetime.now(UTC)
    rs_token = jwt.encode(
        {
            "sub": sub,
            "email": "bob@example.com",
            "aud": "authenticated",
            "iss": f"{TEST_SUPABASE_URL}/auth/v1",
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(hours=1)).timestamp()),
        },
        private_key,
        algorithm="RS256",
        headers={"kid": "test-kid-1"},
    )

    resp = client.get("/api/auth/me", headers={"Authorization": f"Bearer {rs_token}"})
    assert resp.status_code == 200
    assert resp.json()["user"]["email"] == "bob@example.com"


def test_supabase_unconfigured_and_email_confirmation_pending(
    auth_env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, _session_factory, _settings = auth_env
    unconfigured = _make_settings(supabase_url="", supabase_anon_key="", supabase_jwt_secret="")
    app.dependency_overrides[get_supabase_auth_client] = lambda: SupabaseAuthClient(
        settings=unconfigured
    )
    resp_503 = client.post(
        "/api/auth/login",
        json={"email": "x@example.com", "password": "secretpassword"},
    )
    assert resp_503.status_code == 503

    # Email confirmation pending (Supabase returns user without access_token).
    configured = _make_settings()
    pending_sub = str(uuid4())

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"user": {"id": pending_sub, "email": "pending@example.com"}},
        )

    _install_mock_supabase(configured, handler)
    signup_resp = client.post(
        "/api/auth/signup",
        json={"email": "pending@example.com", "password": "strongpassword123"},
    )
    assert signup_resp.status_code == 201
    assert signup_resp.json()["requires_email_confirmation"] is True
    assert signup_resp.json()["access_token"] is None


def test_profile_update_and_cross_user_isolation(
    auth_env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, session_factory, _settings = auth_env

    token_a = client.post(
        "/api/eval/token",
        json={"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 400},
    ).json()["token"]
    token_b = client.post(
        "/api/eval/token",
        json={"diet": "nonveg", "allergens": [], "city": "Chennai", "budget": 900},
    ).json()["token"]

    headers_a = {"Authorization": f"Bearer {token_a}"}
    headers_b = {"Authorization": f"Bearer {token_b}"}

    prof_a = client.get("/api/profile", headers=headers_a).json()
    prof_b = client.get("/api/profile", headers=headers_b).json()

    # Cross-user GET and PUT must be rejected with 403.
    assert client.get(f"/api/profiles/{prof_b['id']}", headers=headers_a).status_code == 403
    assert (
        client.put(
            f"/api/profiles/{prof_b['id']}",
            headers=headers_a,
            json={"diet": "jain", "default_budget": 100},
        ).status_code
        == 403
    )

    # User B's profile remains completely untouched.
    prof_b_after = client.get("/api/profile", headers=headers_b).json()
    assert prof_b_after["diet"] == "nonveg"
    assert prof_b_after["default_budget"] == 900

    # User A can update their own profile; changing city refreshes centroid fallback coords.
    updated_a = client.patch(
        "/api/profile",
        headers=headers_a,
        json={"city": "Hyderabad", "address_line": "Gachibowli", "diet": "jain"},
    )
    assert updated_a.status_code == 200
    body_a = updated_a.json()
    assert body_a["city"] == "Hyderabad"
    assert body_a["lat"] == CITY_CENTROIDS["hyderabad"].lat
    assert body_a["lng"] == CITY_CENTROIDS["hyderabad"].lng
    assert body_a["diet"] == "jain"
    assert body_a["address_line"] == "Gachibowli"

    # Self-access by profile ID works.
    assert client.get(f"/api/profiles/{prof_a['id']}", headers=headers_a).status_code == 200

    # Non-existent profile ID returns 404.
    assert client.get(f"/api/profiles/{uuid4()}", headers=headers_a).status_code == 404

    # Mass-assignment rejected.
    assert (
        client.put(
            "/api/profile",
            headers=headers_a,
            json={"user_id": prof_b["user_id"]},
        ).status_code
        == 422
    )

    # Shared ownership helpers enforce isolation on future resources (e.g., Conversations).
    with session_factory() as db:
        user_a = db.scalars(select(User).where(User.id == UUID(prof_a["user_id"]))).one()
        user_b = db.scalars(select(User).where(User.id == UUID(prof_b["user_id"]))).one()
        conv_b = Conversation(user_id=user_b.id, title="B secret chat", state_json={})
        db.add(conv_b)
        db.commit()

        with pytest.raises(HTTPException) as exc_403:
            get_owned_or_403(db, Conversation, conv_b.id, user_a.id, resource_name="conversation")
        assert exc_403.value.status_code == 403

        with pytest.raises(HTTPException) as exc_404:
            get_owned_or_404(db, Conversation, conv_b.id, user_a.id, resource_name="conversation")
        assert exc_404.value.status_code == 404

        scoped_a = db.scalars(
            scope_query_to_user(select(Conversation), Conversation, user_a.id)
        ).all()
        assert scoped_a == []
        scoped_b = db.scalars(
            scope_query_to_user(select(Conversation), Conversation, user_b.id)
        ).all()
        assert len(scoped_b) == 1
