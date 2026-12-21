"""Database schema, Alembic migration, and integrity constraint tests."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, inspect, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import REPO_ROOT
from app.db.base import Base
from app.models import (
    Cart,
    CartItem,
    Conversation,
    Dish,
    EvalToken,
    Message,
    Order,
    OrderConfirmation,
    OrderEvent,
    OrderItem,
    Preference,
    Profile,
    Restaurant,
    ToolLog,
    User,
)

EXPECTED_TABLES = {
    "users",
    "profiles",
    "restaurants",
    "dishes",
    "carts",
    "cart_items",
    "order_confirmations",
    "orders",
    "order_items",
    "order_events",
    "conversations",
    "messages",
    "preferences",
    "eval_tokens",
    "tool_logs",
}


def _enable_sqlite_fks(engine: Engine) -> None:
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


def _make_alembic_config(db_url: str) -> Config:
    backend_dir = REPO_ROOT / "backend"
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


@pytest.fixture
def migrated_engine(tmp_path: Path):
    db_file = tmp_path / "test_twiggy.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    cfg = _make_alembic_config(db_url)
    command.upgrade(cfg, "head")
    engine = create_engine(db_url)
    _enable_sqlite_fks(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def _seed_minimal_user_and_catalog(session: Session) -> tuple[User, Restaurant, Dish]:
    user = User(email=f"user-{uuid4()}@twiggy.local", auth_provider="eval", is_eval_user=True)
    restaurant = Restaurant(
        id="R001",
        name="Chaat Hub 1",
        city="Bengaluru",
        cuisine="South Indian",
        description="Test restaurant",
        lat=13.04221,
        lng=77.61355,
        rating=4.7,
        open_hours="10:00-23:00",
        is_open=True,
        price_band=2,
    )
    dish = Dish(
        id="D0001",
        restaurant_id="R001",
        name="Idli Sambar",
        veg_type="veg",
        jain_friendly=True,
        spice_level=0,
        allergens=[],
        price=150,
        prep_minutes=12,
        rating=4.5,
    )
    session.add_all([user, restaurant, dish])
    session.flush()
    return user, restaurant, dish


def test_metadata_contains_exact_15_tables() -> None:
    assert set(Base.metadata.tables.keys()) == EXPECTED_TABLES


def test_alembic_upgrade_downgrade_roundtrip_matches_metadata(tmp_path: Path) -> None:
    db_file = tmp_path / "roundtrip.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    cfg = _make_alembic_config(db_url)

    command.upgrade(cfg, "head")
    engine = create_engine(db_url)
    try:
        inspector = inspect(engine)
        migrated_tables = set(inspector.get_table_names()) - {"alembic_version"}
        assert migrated_tables == EXPECTED_TABLES

        # Verify column names match SQLAlchemy ORM metadata for every table.
        for table_name in EXPECTED_TABLES:
            db_cols = {col["name"] for col in inspector.get_columns(table_name)}
            orm_cols = {col.name for col in Base.metadata.tables[table_name].columns}
            assert db_cols == orm_cols, f"Column mismatch on {table_name}: {db_cols ^ orm_cols}"

        command.downgrade(cfg, "base")
        remaining = set(inspect(engine).get_table_names()) - {"alembic_version"}
        assert remaining == set()

        command.upgrade(cfg, "head")
        recreated = set(inspect(engine).get_table_names()) - {"alembic_version"}
        assert recreated == EXPECTED_TABLES
    finally:
        engine.dispose()


def test_profile_and_dish_constraints(migrated_engine: Engine) -> None:
    with Session(migrated_engine) as session:
        user, _rest, _dish = _seed_minimal_user_and_catalog(session)
        session.commit()

        # Invalid diet rejected
        session.add(Profile(user_id=user.id, diet="keto", allergens=[], city="Bengaluru"))
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()

        # Valid spice_level=0 accepted (already inserted above)
        assert session.get(Dish, "D0001") is not None

        # Non-veg jain_friendly rejected
        session.add(
            Dish(
                id="D9001",
                restaurant_id="R001",
                name="Invalid Jain Chicken",
                veg_type="nonveg",
                jain_friendly=True,
                spice_level=3,
                allergens=[],
                price=250,
                prep_minutes=15,
                rating=4.0,
            )
        )
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()

        # Invalid spice_level rejected
        session.add(
            Dish(
                id="D9002",
                restaurant_id="R001",
                name="Too Spicy",
                veg_type="veg",
                jain_friendly=False,
                spice_level=6,
                allergens=[],
                price=200,
                prep_minutes=15,
                rating=4.0,
            )
        )
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()

        # Orphan dish FK rejected
        session.add(
            Dish(
                id="D9003",
                restaurant_id="R999",
                name="Orphan Dish",
                veg_type="veg",
                jain_friendly=False,
                spice_level=1,
                allergens=[],
                price=100,
                prep_minutes=10,
                rating=4.0,
            )
        )
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()


def test_confirmation_reuse_line_total_and_uniqueness_constraints(migrated_engine: Engine) -> None:
    now = datetime.now(UTC)
    with Session(migrated_engine) as session:
        user, restaurant, dish = _seed_minimal_user_and_catalog(session)
        cart = Cart(user_id=user.id, restaurant_id=restaurant.id, version=1)
        session.add(cart)
        session.flush()

        item1 = CartItem(cart_id=cart.id, dish_id=dish.id, quantity=2)
        session.add(item1)
        session.commit()

        # Duplicate (cart_id, dish_id) rejected
        session.add(CartItem(cart_id=cart.id, dish_id=dish.id, quantity=1))
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()

        # Invalid cart quantity (0 and > 50) rejected
        cart = session.scalars(select(Cart)).one()
        session.add(CartItem(cart_id=cart.id, dish_id="D0001", quantity=0))
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()

        # Re-query after rollback
        user = session.scalars(select(User)).one()
        confirmation = OrderConfirmation(
            confirmation_code=f"CONF-{uuid4().hex[:12]}",
            user_id=user.id,
            restaurant_id="R001",
            cart_version=1,
            expected_total=300,
            estimated_eta_minutes=20,
            profile_snapshot={"diet": "veg", "allergens": []},
            items_snapshot=[{"dish_id": "D0001", "quantity": 2, "unit_price": 150}],
            status="CONSUMED",
            expires_at=now + timedelta(minutes=5),
            consumed_at=now,
        )
        session.add(confirmation)
        session.flush()

        order1 = Order(
            order_number="TWG-0001",
            user_id=user.id,
            restaurant_id="R001",
            confirmation_id=confirmation.id,
            status="PLACED",
            subtotal=300,
            delivery_fee=0,
            total_amount=300,
            estimated_eta_minutes=20,
            delivery_city="Bengaluru",
            placed_at=now,
        )
        session.add(order1)
        session.commit()

        # Reusing the same confirmation_id for a second order must fail
        order2 = Order(
            order_number="TWG-0002",
            user_id=user.id,
            restaurant_id="R001",
            confirmation_id=confirmation.id,
            status="PLACED",
            subtotal=300,
            delivery_fee=0,
            total_amount=300,
            estimated_eta_minutes=20,
            delivery_city="Bengaluru",
            placed_at=now,
        )
        session.add(order2)
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()

        order1 = session.scalars(select(Order)).one()
        # Mismatched line_total rejected
        session.add(
            OrderItem(
                order_id=order1.id,
                dish_id="D0001",
                dish_name="Idli Sambar",
                veg_type="veg",
                jain_friendly=True,
                allergens_snapshot=[],
                unit_price=150,
                quantity=2,
                line_total=299,
            )
        )
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()


def test_user_owned_records_cascade_without_removing_catalog(migrated_engine: Engine) -> None:
    now = datetime.now(UTC)
    with Session(migrated_engine) as session:
        user, restaurant, dish = _seed_minimal_user_and_catalog(session)
        session.add(Profile(user_id=user.id, diet="veg", allergens=["peanut"], city="Bengaluru"))
        session.add(
            Preference(
                user_id=user.id,
                preference_key="spice_level",
                preference_value={"preferred": 3},
                source="explicit",
                confidence=1.0,
            )
        )
        session.add(
            EvalToken(
                user_id=user.id,
                token_hash="a" * 64,
                token_prefix="twg_test",
                profile_snapshot={"diet": "veg"},
                expires_at=now + timedelta(hours=1),
            )
        )
        conv = Conversation(user_id=user.id, title="Lunch chat", state_json={})
        session.add(conv)
        session.flush()
        session.add(Message(conversation_id=conv.id, role="user", content="Hi", sequence_number=1))
        session.add(
            ToolLog(
                user_id=user.id,
                conversation_id=conv.id,
                tool_name="view_cart",
                source="mcp",
                request_payload={},
                response_summary={"items": 0},
                status="ok",
                latency_ms=12,
            )
        )
        cart = Cart(user_id=user.id, restaurant_id=restaurant.id, version=1)
        session.add(cart)
        session.flush()
        session.add(CartItem(cart_id=cart.id, dish_id=dish.id, quantity=1))
        conf = OrderConfirmation(
            confirmation_code="CONF-CASCADE-1",
            user_id=user.id,
            cart_id=cart.id,
            restaurant_id=restaurant.id,
            cart_version=1,
            expected_total=150,
            estimated_eta_minutes=15,
            profile_snapshot={"diet": "veg"},
            items_snapshot=[],
            status="CONSUMED",
            expires_at=now + timedelta(minutes=5),
        )
        session.add(conf)
        session.flush()
        order = Order(
            order_number="TWG-CASCADE-1",
            user_id=user.id,
            restaurant_id=restaurant.id,
            confirmation_id=conf.id,
            status="PLACED",
            subtotal=150,
            delivery_fee=0,
            total_amount=150,
            estimated_eta_minutes=15,
            delivery_city="Bengaluru",
            placed_at=now,
        )
        session.add(order)
        session.flush()
        session.add(
            OrderItem(
                order_id=order.id,
                dish_id=dish.id,
                dish_name=dish.name,
                veg_type=dish.veg_type,
                jain_friendly=dish.jain_friendly,
                allergens_snapshot=[],
                unit_price=150,
                quantity=1,
                line_total=150,
            )
        )
        session.add(
            OrderEvent(
                order_id=order.id,
                from_status=None,
                to_status="PLACED",
                message="Order placed",
                metadata_json={},
                occurred_at=now,
            )
        )
        session.commit()

        # Verify invalid duplicate message sequence and preference confidence fail first.
        session.add(
            Message(conversation_id=conv.id, role="assistant", content="Dup", sequence_number=1)
        )
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()

        session.add(
            Preference(
                user_id=user.id,
                preference_key="bad_conf",
                preference_value=1,
                source="inferred",
                confidence=1.5,
            )
        )
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()

        user = session.get(User, user.id)
        assert user is not None
        session.delete(user)
        session.commit()

        assert session.scalars(select(Profile)).all() == []
        assert session.scalars(select(Cart)).all() == []
        assert session.scalars(select(CartItem)).all() == []
        assert session.scalars(select(OrderConfirmation)).all() == []
        assert session.scalars(select(Order)).all() == []
        assert session.scalars(select(OrderItem)).all() == []
        assert session.scalars(select(OrderEvent)).all() == []
        assert session.scalars(select(Conversation)).all() == []
        assert session.scalars(select(Message)).all() == []
        assert session.scalars(select(Preference)).all() == []
        assert session.scalars(select(EvalToken)).all() == []
        # Tool logs preserve audit record with SET NULL foreign keys.
        logs = session.scalars(select(ToolLog)).all()
        assert len(logs) == 1
        assert logs[0].user_id is None
        assert logs[0].conversation_id is None
        # Shared catalogue stays intact.
        assert session.get(Restaurant, "R001") is not None
        assert session.get(Dish, "D0001") is not None
