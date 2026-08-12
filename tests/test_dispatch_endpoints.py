from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient, ASGITransport
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import hash_password
from app.db.session import get_db as get_db_dep
from app.main import app
from app.models.enums import PlatformType, UserRole
from app.models.platform import PlatformConfig
from app.models.recipient import Recipient, RecipientIdentity
from app.models.user import User


async def create_test_operator(db: AsyncSession, password: str = "Test12345!") -> User:
    user = User(
        full_name="Test Operator",
        username="testoperator",
        email="operator@example.com",
        password_hash=hash_password(password),
        role=UserRole.operator,
        is_active=True,
        must_change_password=False,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def create_platform_config(db: AsyncSession, platform: PlatformType) -> PlatformConfig:
    config = PlatformConfig(
        platform=platform,
        is_enabled=True,
        last_health_ok=True,
        created_by_user_id=None,
    )
    db.add(config)
    await db.commit()
    await db.refresh(config)
    return config


async def create_test_recipient(db: AsyncSession, platform: PlatformType) -> Recipient:
    recipient = Recipient(
        display_name="Test Recipient",
        kind="User",
        is_active=True,
        created_by_user_id=None,
    )
    db.add(recipient)
    await db.flush()
    identity = RecipientIdentity(
        recipient_id=recipient.id,
        platform=platform,
        external_id="recipient-123",
    )
    db.add(identity)
    await db.commit()
    await db.refresh(recipient)
    return recipient


async def login_operator(client: AsyncClient) -> str:
    response = await client.post(
        "/api/auth/login",
        json={"username": "testoperator", "password": "Test12345!"},
    )
    assert response.status_code == 200
    return response.json()["accessToken"]


@pytest.fixture(autouse=True)
def disable_realtime(monkeypatch):
    async def _noop_loop():
        return

    monkeypatch.setattr("app.services.realtime.redis_subscriber_loop", _noop_loop)
    yield


@pytest.mark.asyncio
async def test_create_preview_and_get_dispatch_draft(test_db: AsyncSession):
    await create_test_operator(test_db)
    await create_platform_config(test_db, PlatformType.bale)
    recipient = await create_test_recipient(test_db, PlatformType.bale)

    async with AsyncClient(transport=ASGITransport(app), base_url="http://testserver") as client:
        token = await login_operator(client)

        create_response = await client.post(
            "/api/dispatch-jobs",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "title": "تست ارسال",
                "bodyHtml": "<p>متن تست</p>",
                "selectedRecipientIds": [str(recipient.id)],
                "targetPlatforms": ["Bale"],
            },
        )

        assert create_response.status_code == 201
        job = create_response.json()
        assert job["title"] == "تست ارسال"
        assert job["status"] == "Draft"
        # create_draft doesn't set recipients/platforms (Draft is editable via PUT)
        assert job["selectedRecipientIds"] == []
        assert job["targetPlatforms"] == []

        # set recipients and platforms via update
        upd = await client.put(
            f"/api/dispatch-jobs/{job['id']}",
            headers={"Authorization": f"Bearer {token}"},
            json={"recipientIds": [str(recipient.id)], "targetPlatforms": ["Bale"]},
        )
        assert upd.status_code == 200
        job = upd.json()
        assert job["selectedRecipientIds"] == [str(recipient.id)]
        assert job["targetPlatforms"] == ["Bale"]

        detail_response = await client.get(
            f"/api/dispatch-jobs/{job['id']}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert detail_response.status_code == 200
        assert detail_response.json()["id"] == job["id"]

        preview_response = await client.post(
            f"/api/dispatch-jobs/{job['id']}/preview",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert preview_response.status_code == 200
        preview = preview_response.json()
        assert preview["totalRecipients"] == 1
        assert preview["totalTargets"] == 1
        assert preview["breakdownByPlatform"]["Bale"] == 1

        list_response = await client.get(
            "/api/dispatch-jobs",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert list_response.status_code == 200
        assert list_response.json()["totalCount"] == 1
        assert list_response.json()["items"][0]["id"] == job["id"]


@pytest.mark.asyncio
async def test_schedule_and_cancel_dispatch_job(test_db: AsyncSession, monkeypatch):
    await create_test_operator(test_db)
    await create_platform_config(test_db, PlatformType.bale)
    recipient = await create_test_recipient(test_db, PlatformType.bale)

    async with AsyncClient(transport=ASGITransport(app), base_url="http://testserver") as client:
        token = await login_operator(client)

        create_response = await client.post(
            "/api/dispatch-jobs",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "title": "زمان‌بندی ارسال",
                "bodyHtml": "<p>متن زمان‌بندی</p>",
                "selectedRecipientIds": [str(recipient.id)],
                "targetPlatforms": ["Bale"],
            },
        )
        assert create_response.status_code == 201
        job_id = create_response.json()["id"]

        # update draft to include recipients and platforms (aliases: recipientIds, targetPlatforms)
        update_resp = await client.put(
            f"/api/dispatch-jobs/{job_id}",
            headers={"Authorization": f"Bearer {token}"},
            json={"recipientIds": [str(recipient.id)], "targetPlatforms": ["Bale"]},
        )
        assert update_resp.status_code == 200

        monkeypatch.setattr("app.services.dispatch_service.scheduling_service.schedule", lambda *_: "scheduled-task")
        monkeypatch.setattr("app.services.dispatch_service.scheduling_service.cancel", lambda *_: True)

        schedule_time = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
        schedule_response = await client.post(
            f"/api/dispatch-jobs/{job_id}/schedule",
            headers={"Authorization": f"Bearer {token}"},
            json={"scheduledAtUtc": schedule_time},
        )
        assert schedule_response.status_code == 202
        scheduled = schedule_response.json()
        assert scheduled["status"] == "Scheduled"
        assert scheduled["totalTargets"] == 1

        cancel_response = await client.post(
            f"/api/dispatch-jobs/{job_id}/cancel",
            headers={"Authorization": f"Bearer {token}"},
            json={"reason": "نیاز نیست"},
        )
        assert cancel_response.status_code == 200
        assert cancel_response.json()["status"] == "Cancelled"
