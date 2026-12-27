"""Regression tests for Supabase auth user sync, duplicate signups, races, and conflicts."""

from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import jwt
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.auth.dependencies import get_supabase_auth_client
from app.auth.security import (
    AuthError,
    clear_jwks_cache,
    resolve_authenticated_user,
    sync_supabase_user,
)
from app.auth.supabase_client import SupabaseAuthClient
from app.core.config import REPO_ROOT, Settings, get_settings
from app.db.session import get_db
from app.main import create_app
from app.models import Cart, Order, OrderConfirmation, Preference, Profile, Restaurant, User

TEST_JWT_SECRET = "auth-sync-regression-hs256-secret-key-length-32+"
TEST_SUPABASE_URL = "https://example-project.supabase.co"
TEST_ANON_KEY = "test-public-anon-key"
ALLOWED_ORIGIN = "https://twiggy-genie-xi-orpin.vercel.app"


def _settings(**overrides: Any) -> Settings:
    data: dict[str, Any] = {
        "supabase_url": TEST_SUPABASE_URL,
        "supabase_anon_key": TEST_ANON_KEY,
        "supabase_jwt_secret": TEST_JWT_SECRET,
        "supabase_jwt_audience": "authenticated",
        "cors_origins": f"{ALLOWED_ORIGIN},http://localhost:5173",
        "eval_token_expire_minutes": 60,
    }
    data.update(overrides)
    return Settings(_env_file=None, **data)


def _jwt_for(sub: str, email: str = "user@example.com") -> str:
    now = datetime.now(UTC)
    return jwt.encode(
        {
            "sub": sub,
            "email": email,
            "aud": "authenticated",
            "iss": f"{TEST_SUPABASE_URL}/auth/v1",
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(hours=1)).timestamp()),
            "role": "authenticated",
        },
        TEST_JWT_SECRET,
        algorithm="HS256",
    )


@pytest.fixture
def env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[tuple[TestClient, sessionmaker[Session], Settings]]:
    db_file = tmp_path / "auth_sync_reg.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    backend_dir = REPO_ROOT / "backend"
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")

    engine: Engine = create_engine(
        db_url,
        connect_args={"check_same_thread": False, "timeout": 15},
    )

    @event.listens_for(engine, "connect")
    def _fk(dbapi_conn, _rec) -> None:
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    sf = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    monkeypatch.setenv("CORS_ORIGINS", f"{ALLOWED_ORIGIN},http://localhost:5173")
    get_settings.cache_clear()
    settings = _settings()
    test_app = create_app()

    def _override_db() -> Generator[Session]:
        s = sf()
        try:
            yield s
        finally:
            s.close()

    test_app.dependency_overrides[get_db] = _override_db
    test_app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(test_app)
    client._twg_app = test_app  # type: ignore[attr-defined]
    try:
        yield client, sf, settings
    finally:
        test_app.dependency_overrides.clear()
        get_settings.cache_clear()
        clear_jwks_cache()
        engine.dispose()


def _mock_supa(client: TestClient, settings: Settings, handler) -> None:
    target_app = client._twg_app  # type: ignore[attr-defined]
    target_app.dependency_overrides[get_supabase_auth_client] = lambda: SupabaseAuthClient(
        settings=settings,
        transport=httpx.MockTransport(handler),
    )


def test_existing_user_login_preserves_profile_cart_orders_and_preferences(
    env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, sf, settings = env
    sub = str(uuid4())
    email = "repeat@example.com"
    tok = _jwt_for(sub, email)

    with sf() as db:
        rest = Restaurant(
            id="R901",
            name="Test Diner",
            city="Bengaluru",
            cuisine="South Indian",
            description="Safe",
            lat=12.97,
            lng=77.59,
            rating=4.5,
            open_hours="09:00-22:00",
            is_open=True,
            price_band=2,
        )
        u = User(
            external_auth_id=sub,
            email=email,
            display_name="Repeat User",
            auth_provider="supabase",
            is_eval_user=False,
            is_active=True,
        )
        db.add_all([rest, u])
        db.flush()
        db.add(
            Profile(
                user_id=u.id,
                diet="jain",
                allergens=["peanut"],
                city="Mumbai",
                default_budget=700,
            )
        )
        db.add(Cart(user_id=u.id, restaurant_id="R901", version=4))
        db.add(
            Preference(
                user_id=u.id,
                preference_key="favorite_cuisines",
                preference_value=["South Indian"],
                source="order_history",
                confidence=0.9,
            )
        )
        conf = OrderConfirmation(
            confirmation_code="CONF-AUTH-KEEP1",
            user_id=u.id,
            restaurant_id="R901",
            cart_version=4,
            expected_total=250,
            estimated_eta_minutes=20,
            status="CONSUMED",
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
            consumed_at=datetime.now(UTC),
        )
        db.add(conf)
        db.flush()
        db.add(
            Order(
                order_number="TWG-AUTH-KEEP1",
                user_id=u.id,
                restaurant_id="R901",
                confirmation_id=conf.id,
                status="PLACED",
                subtotal=250,
                delivery_fee=0,
                total_amount=250,
                estimated_eta_minutes=20,
                delivery_city="Mumbai",
            )
        )
        db.commit()
        original_user_id = u.id

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/auth/v1/token"
        return httpx.Response(
            200,
            json={
                "access_token": tok,
                "refresh_token": "r-tok",
                "expires_in": 3600,
                "user": {"id": sub, "email": email},
            },
        )

    _mock_supa(client, settings, handler)
    res = client.post("/api/auth/login", json={"email": email, "password": "password123"})
    assert res.status_code == 200
    assert res.json()["user"]["id"] == str(original_user_id)
    assert res.json()["profile"]["diet"] == "jain"
    assert res.json()["profile"]["default_budget"] == 700

    with sf() as db:
        assert len(db.scalars(select(User)).all()) == 1
        assert db.scalars(select(Cart)).one().version == 4
        assert len(db.scalars(select(Order)).all()) == 1
        assert len(db.scalars(select(Preference)).all()) == 1


def test_duplicate_signup_obfuscated_and_explicit_do_not_insert_or_enumerate(
    env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, sf, settings = env
    real_sub = str(uuid4())
    email = "owner@example.com"

    with sf() as db:
        db.add(
            User(
                external_auth_id=real_sub,
                email=email,
                auth_provider="supabase",
                is_eval_user=False,
                is_active=True,
            )
        )
        db.commit()

    # Case 1: Supabase obfuscated duplicate signup (HTTP 200, random fake id, identities: []).
    def obf_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "user": {
                    "id": str(uuid4()),  # fake synthetic ID
                    "email": email,
                    "identities": [],
                }
            },
        )

    _mock_supa(client, settings, obf_handler)
    r_obf = client.post(
        "/api/auth/signup",
        json={"email": email, "password": "strongpassword123", "city": "Bengaluru"},
    )
    assert r_obf.status_code == 201
    obf_body = r_obf.json()
    assert obf_body["access_token"] is None
    assert obf_body["requires_email_confirmation"] is True
    assert obf_body["user"] is None
    assert obf_body["profile"] is None
    assert "if this email is available" in (obf_body["message"] or "").lower()

    # Case 2: Non-obfuscated Supabase duplicate (422 "User already registered").
    def dup_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"msg": "User already registered"})

    _mock_supa(client, settings, dup_handler)
    r_dup = client.post(
        "/api/auth/signup",
        json={"email": email, "password": "strongpassword123", "city": "Bengaluru"},
    )
    assert r_dup.status_code == 201
    assert r_dup.json() == obf_body  # externally indistinguishable!

    # Case 3: Genuine new signup awaiting email confirmation returns same shape (no oracle).
    def new_pending_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "user": {
                    "id": str(uuid4()),
                    "email": "brandnew@example.com",
                    "identities": [{"id": "ident-1"}],
                }
            },
        )

    _mock_supa(client, settings, new_pending_handler)
    r_new = client.post(
        "/api/auth/signup",
        json={
            "email": "brandnew@example.com",
            "password": "strongpassword123",
            "city": "Bengaluru",
        },
    )
    assert r_new.status_code == 201
    assert r_new.json() == obf_body

    with sf() as db:
        users = db.scalars(select(User)).all()
        assert len(users) == 2
        owner = next(u for u in users if u.email == email)
        assert owner.external_auth_id == real_sub  # untouched!


def test_identity_conflict_never_auto_links_by_email_and_returns_409(
    env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, sf, settings = env
    original_sub = str(uuid4())
    conflicting_sub = str(uuid4())
    email = "conflict@example.com"

    with sf() as db:
        orig = User(
            external_auth_id=original_sub,
            email=email,
            auth_provider="supabase",
            is_eval_user=False,
            is_active=True,
        )
        db.add(orig)
        db.commit()
        orig_id = orig.id

    conflict_jwt = _jwt_for(conflicting_sub, email)

    def login_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "access_token": conflict_jwt,
                "refresh_token": "r",
                "expires_in": 3600,
                "user": {"id": conflicting_sub, "email": email},
            },
        )

    _mock_supa(client, settings, login_handler)
    # Login conflict -> 409 (not 500, and CORS header retained!)
    r_login = client.post(
        "/api/auth/login",
        json={"email": email, "password": "password123"},
        headers={"Origin": ALLOWED_ORIGIN},
    )
    assert r_login.status_code == 409
    assert "conflict" in r_login.json()["detail"].lower()
    assert str(orig_id) not in r_login.text
    assert r_login.headers.get("access-control-allow-origin") == ALLOWED_ORIGIN

    # Verified signup conflict -> 409
    r_signup = client.post(
        "/api/auth/signup",
        json={"email": email, "password": "strongpassword123", "city": "Bengaluru"},
    )
    assert r_signup.status_code == 409

    # Shared JWT resolver (FastAPI + /mcp) conflict -> AuthError(409)
    with sf() as db:
        with pytest.raises(AuthError) as exc_info:
            resolve_authenticated_user(conflict_jwt, db, settings)
        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "account_conflict"

        # Original owner row MUST remain completely intact & unmerged.
        rows = db.scalars(select(User).where(User.email == email)).all()
        assert len(rows) == 1
        assert rows[0].external_auth_id == original_sub


def test_concurrent_user_sync_resolves_to_single_user(
    env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    _client, sf, _settings = env
    sub = str(uuid4())
    email = "race@example.com"

    def _worker(_idx: int) -> str:
        with sf() as db:
            user, _created = sync_supabase_user(
                db,
                external_auth_id=sub,
                email=email,
                display_name="Race User",
                initial_profile=None,
                create_cart_on_create=True,
            )
            return str(user.id)

    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(_worker, range(4)))

    assert len(set(ids)) == 1
    with sf() as db:
        assert len(db.scalars(select(User).where(User.external_auth_id == sub)).all()) == 1
        assert len(db.scalars(select(Cart)).all()) == 1


def test_auth_error_status_codes_and_cors_headers(
    env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, _sf, settings = env

    # Invalid credentials -> 401 + CORS
    _mock_supa(
        client,
        settings,
        lambda req: httpx.Response(400, json={"error_description": "Invalid login credentials"}),
    )
    r401 = client.post(
        "/api/auth/login",
        json={"email": "a@example.com", "password": "wrong"},
        headers={"Origin": ALLOWED_ORIGIN},
    )
    assert r401.status_code == 401
    assert r401.headers.get("access-control-allow-origin") == ALLOWED_ORIGIN

    # Unconfirmed email -> 403 + CORS
    _mock_supa(
        client,
        settings,
        lambda req: httpx.Response(400, json={"error_description": "Email not confirmed"}),
    )
    r403 = client.post(
        "/api/auth/login",
        json={"email": "a@example.com", "password": "correct"},
        headers={"Origin": ALLOWED_ORIGIN},
    )
    assert r403.status_code == 403

    # Supabase rate limit -> 429 + Retry-After + CORS
    _mock_supa(
        client,
        settings,
        lambda req: httpx.Response(
            429,
            headers={"Retry-After": "42"},
            json={"msg": "Request rate limit reached"},
        ),
    )
    r429 = client.post(
        "/api/auth/login",
        json={"email": "a@example.com", "password": "correct"},
        headers={"Origin": ALLOWED_ORIGIN},
    )
    assert r429.status_code == 429
    assert r429.headers.get("retry-after") == "42"
    assert r429.headers.get("access-control-allow-origin") == ALLOWED_ORIGIN

    # Quick Start eval token remains untouched and functional.
    r_eval = client.post(
        "/api/eval/token",
        json={"diet": "veg", "city": "Bengaluru", "budget": 500},
    )
    assert r_eval.status_code == 200
    assert list(r_eval.json().keys()) == ["token"]
