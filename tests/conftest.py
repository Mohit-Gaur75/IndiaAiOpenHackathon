import hashlib
import hmac
import json
import os
import time
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

# Configure test env before importing app
os.environ["USE_MEMORY_REDIS"] = "true"
os.environ["RUN_EMBEDDED_WORKER"] = "false"
os.environ["RATE_LIMIT_ENABLED"] = "false"
os.environ["ENABLE_EVAL_HOOKS"] = "true"
os.environ["PAYMENT_WEBHOOK_SECRET"] = "whsec_aiopen_r2_test"

from app import database as db_module  # noqa: E402
from app.database import Base  # noqa: E402
from app.main import app  # noqa: E402
from app.redis_client import InMemoryRedis, set_redis_client  # noqa: E402


@pytest_asyncio.fixture
async def test_env(tmp_path):
    db_path = tmp_path / "test.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}",
        connect_args={"check_same_thread": False},
        future=True,
    )
    session_maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    orig_engine = db_module.engine
    orig_session_local = db_module.AsyncSessionLocal
    db_module.engine = engine
    db_module.AsyncSessionLocal = session_maker

    # Also patch AsyncSessionLocal in dispatch_worker
    from app.workers import dispatch_worker
    orig_worker_session = dispatch_worker.AsyncSessionLocal
    dispatch_worker.AsyncSessionLocal = session_maker

    async def override_get_db():
        async with session_maker() as session:
            yield session

    app.dependency_overrides[db_module.get_db] = override_get_db

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    mem_redis = InMemoryRedis()
    set_redis_client(mem_redis)

    yield {"engine": engine, "session_maker": session_maker, "redis": mem_redis}

    app.dependency_overrides.clear()
    db_module.engine = orig_engine
    db_module.AsyncSessionLocal = orig_session_local
    dispatch_worker.AsyncSessionLocal = orig_worker_session
    await engine.dispose()


@pytest_asyncio.fixture
async def client(test_env):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


def sign_webhook(payload: dict, secret: str = "whsec_aiopen_r2_test", ts: int | None = None) -> tuple[bytes, str]:
    raw = json.dumps(payload).encode("utf-8")
    t = str(ts if ts is not None else int(time.time()))
    sig = hmac.new(secret.encode("utf-8"), f"{t}.".encode("utf-8") + raw, hashlib.sha256).hexdigest()
    return raw, f"t={t},v1={sig}"
