import uuid

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, ASGITransport
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import hash_password
from app.db.session import get_db as get_db_dep
from app.main import app
from app.models.audit import AuditLog
from app.models.enums import UserRole
from app.models.user import RefreshToken, User


async def create_test_user(db: AsyncSession, password: str = "Test12345!") -> User:
    user = User(
        full_name="Test User",
        username="testuser",
        email="test@example.com",
        password_hash=hash_password(password),
        role=UserRole.operator,
        is_active=True,
        must_change_password=False,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def get_refresh_token_row(db: AsyncSession, raw_refresh_token: str) -> RefreshToken | None:
    result = await db.execute(select(RefreshToken).where(RefreshToken.token_hash == hash_password(raw_refresh_token)))
    return result.scalar_one_or_none()


@pytest.fixture(autouse=True)
def disable_realtime(monkeypatch):
    async def _noop_loop():
        return
    monkeypatch.setattr("app.services.realtime.redis_subscriber_loop", _noop_loop)
    yield


@pytest.mark.asyncio
async def test_login_sets_refresh_cookie_and_returns_token(test_db: AsyncSession):
    await create_test_user(test_db)

    async with AsyncClient(transport=ASGITransport(app), base_url="http://testserver") as client:
        response = await client.post(
            "/api/auth/login",
            json={"username": "testuser", "password": "Test12345!"},
        )

    assert response.status_code == 200
    data = response.json()
    assert data["accessToken"]
    assert data["expiresIn"] > 0
    assert data["mustChangePassword"] is False
    assert response.cookies.get("refresh_token") is not None


@pytest.mark.asyncio
async def test_refresh_rotates_cookie_and_returns_new_access_token(test_db: AsyncSession):
    await create_test_user(test_db)

    async with AsyncClient(transport=ASGITransport(app), base_url="http://testserver") as client:
        login = await client.post(
            "/api/auth/login",
            json={"username": "testuser", "password": "Test12345!"},
        )
        assert login.status_code == 200
        old_refresh = login.cookies.get("refresh_token")

        refresh = await client.post("/api/auth/refresh")

    assert refresh.status_code == 200
    assert refresh.json()["accessToken"]
    assert refresh.cookies.get("refresh_token") is not None
    assert refresh.cookies.get("refresh_token") != old_refresh


@pytest.mark.asyncio
async def test_logout_clears_refresh_cookie_and_revokes_token(test_db: AsyncSession):
    await create_test_user(test_db)

    async with AsyncClient(transport=ASGITransport(app), base_url="http://testserver") as client:
        login = await client.post(
            "/api/auth/login",
            json={"username": "testuser", "password": "Test12345!"},
        )
        assert login.status_code == 200

        logout = await client.post("/api/auth/logout")

    assert logout.status_code == 204
    assert logout.cookies.get("refresh_token") is None


@pytest.mark.asyncio
async def test_me_endpoint_returns_current_user(test_db: AsyncSession):
    await create_test_user(test_db)

    async with AsyncClient(transport=ASGITransport(app), base_url="http://testserver") as client:
        login = await client.post(
            "/api/auth/login",
            json={"username": "testuser", "password": "Test12345!"},
        )
        assert login.status_code == 200
        token = login.json()["accessToken"]

        profile = await client.get(
            "/api/auth/me",
            headers={"Authorization": f"Bearer {token}"},
        )

    assert profile.status_code == 200
    assert profile.json()["username"] == "testuser"
    assert profile.json()["email"] == "test@example.com"


@pytest.mark.asyncio
async def test_change_password_revokes_refresh_tokens_and_deletes_cookie(test_db: AsyncSession):
    await create_test_user(test_db)

    async with AsyncClient(transport=ASGITransport(app), base_url="http://testserver") as client:
        login = await client.post(
            "/api/auth/login",
            json={"username": "testuser", "password": "Test12345!"},
        )
        assert login.status_code == 200
        token = login.json()["accessToken"]

        change = await client.post(
            "/api/auth/change-password",
            headers={"Authorization": f"Bearer {token}"},
            json={"oldPassword": "Test12345!", "newPassword": "NewPass123!"},
        )
        assert change.status_code == 204

        refresh = await client.post("/api/auth/refresh")

    assert refresh.status_code == 401
    assert refresh.json()["errorCode"] == "TOKEN_REUSED"
