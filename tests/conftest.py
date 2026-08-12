import asyncio
import base64
import os
from pathlib import Path

from dotenv import load_dotenv
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from sqlalchemy import text

from app.db.base import Base
import json as _json
from sqlalchemy.types import TypeDecorator, Text
import sqlalchemy.dialects.postgresql as _pg
import uuid as _uuid

# Allow overriding the DATABASE_URL for tests before importing app modules.
# Set `TEST_DATABASE_URL` in the environment to force the test DB URL (useful
# when running tests against a local Postgres container).
test_db_override = os.environ.get("TEST_DATABASE_URL")
if test_db_override:
    os.environ["DATABASE_URL"] = test_db_override


class _SQLiteARRAY(TypeDecorator):
    impl = Text
    cache_ok = True

    def __init__(self, item_type=None, *args, **kwargs):
        super().__init__()

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        # normalize common non-JSON types (UUID, Enum) inside lists
        def _normalize(v):
            try:
                import enum as _enum

                if isinstance(v, _uuid.UUID):
                    return str(v)
                if isinstance(v, _enum.Enum):
                    return v.value
            except Exception:
                pass
            return v

        if isinstance(value, (list, tuple)):
            norm = [_normalize(x) for x in value]
            return _json.dumps(norm)
        return _json.dumps(_normalize(value))

    def process_result_value(self, value, dialect):
        if value is None or value == "":
            return []
        return _json.loads(value)


class _SQLiteUUID(TypeDecorator):
    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, _uuid.UUID):
            return str(value)
        return str(value)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        try:
            return _uuid.UUID(value)
        except Exception:
            return value


# Monkeypatch PostgreSQL types to SQLite-friendly implementations for tests.
_database_url_for_patch = os.environ.get("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
if _database_url_for_patch.startswith("sqlite"):
    _pg.ARRAY = lambda *a, **k: _SQLiteARRAY()
    _pg.UUID = lambda *a, **k: _SQLiteUUID()

import app.models  # noqa: F401 - register models on Base.metadata
from app.db.session import get_db as get_db_dep
from app.main import app
from app.models.audit import AuditLog
from app.models.dispatch import Attachment, DispatchJob, DispatchTarget
from app.models.platform import PlatformConfig
from app.models.recipient import Recipient, RecipientGroup, RecipientGroupMember, RecipientIdentity
from app.models.template import MessageTemplate
from app.models.user import RefreshToken, User

BASE_DIR = Path(__file__).resolve().parent.parent
DOTENV = BASE_DIR / ".env"
EXAMPLE_DOTENV = BASE_DIR / ".env.example"


def _is_valid_b64_key(value: str | None) -> bool:
    if not value:
        return False
    try:
        decoded = base64.urlsafe_b64decode(value)
        return len(decoded) == 32
    except Exception:
        return False


def pytest_configure(config):
    if DOTENV.exists():
        load_dotenv(dotenv_path=DOTENV, override=False)
    elif EXAMPLE_DOTENV.exists():
        load_dotenv(dotenv_path=EXAMPLE_DOTENV, override=False)

    os.environ.setdefault("ENV", "dev")
    os.environ.setdefault("SECRET_KEY", "test-secret-key-not-for-production")
    os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    os.environ.setdefault("REDIS_URL", "redis://localhost:6379/1")
    if not _is_valid_b64_key(os.environ.get("CREDENTIALS_ENCRYPTION_KEY")):
        os.environ["CREDENTIALS_ENCRYPTION_KEY"] = "jN8h3F2qk9zQvX7wYb1cD4eR6tU0iO5pA3sD8fG2hJ4="


@pytest.fixture(scope="function")
async def test_db() -> AsyncSession:
    database_url = os.environ.get("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    # Use SQLite in-memory for default, otherwise use provided DATABASE_URL (e.g. Postgres)
    if database_url.startswith("sqlite"):
        engine = create_async_engine(
            database_url,
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
            echo=False,
        )
    else:
        engine = create_async_engine(database_url, echo=False)
    schema_name = None
    async with engine.begin() as conn:
        # create all required tables; use explicit list for sqlite stability
        if database_url.startswith("sqlite"):
            await conn.run_sync(
                Base.metadata.create_all,
                tables=[
                    User.__table__,
                    RefreshToken.__table__,
                    AuditLog.__table__,
                    Recipient.__table__,
                    PlatformConfig.__table__,
                    DispatchJob.__table__,
                    DispatchTarget.__table__,
                    Attachment.__table__,
                    RecipientIdentity.__table__,
                    RecipientGroup.__table__,
                    RecipientGroupMember.__table__,
                ],
            )
        else:
            # Create a unique schema per test run to guarantee isolation and avoid
            # cross-test contamination from persisted rows. Tables will be created
            # inside this schema by setting the search_path on the connection.
            schema_name = f"test_schema_{_uuid.uuid4().hex[:8]}"
            await conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema_name}"'))
            await conn.execute(text(f'SET search_path TO "{schema_name}"'))
            await conn.run_sync(Base.metadata.create_all)

    async_session = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with async_session() as session:
            yield session
    finally:
        # Clean up the per-test schema for Postgres to remove all data and schema objects.
        if schema_name:
            async with engine.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE'))
        await engine.dispose()


@pytest.fixture(autouse=True)
def disable_realtime(monkeypatch):
    async def _noop_loop():
        return

    monkeypatch.setattr("app.services.realtime.redis_subscriber_loop", _noop_loop)
    yield


@pytest.fixture(autouse=True)
def override_get_db(test_db: AsyncSession):
    async def _get_db() -> AsyncSession:
        yield test_db

    app.dependency_overrides[get_db_dep] = _get_db
    yield
    app.dependency_overrides.pop(get_db_dep, None)
