import json
from datetime import date
from decimal import Decimal
from functools import partial
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest
from dotenv import dotenv_values
from pydantic import SecretStr

from salesbot import playerok_key_cli
from salesbot.healthcheck import playerok_error
from salesbot.integrations.playerok import PlayerokClient
from salesbot.integrations.playerok_official import API_URL, OfficialAccount, OfficialPlayerokError

KEY = "plk_TEST_ONLY"
DAY = date(2026, 12, 5)
ZONE = ZoneInfo("Etc/GMT-2")


def node(**changes):
    return {"id": "tx", "operation": "SELL", "status": "CONFIRMED", "value": "100",
            "createdAt": "2026-12-05T08:00:00Z", "completedAt": None, "props": {"dealId": "deal"}, **changes}


def page(nodes, next_page=False, cursor=None):
    return {"data": {"transactions": {"edges": [{"node": n} for n in nodes],
                                       "pageInfo": {"hasNextPage": next_page, "endCursor": cursor}}}}


def viewer():
    return {"data": {"viewer": {"id": "user-1", "username": "demo", "balance": {"available": "24.12", "pendingIncome": "5"}}}}


@pytest.mark.asyncio
async def test_official_entry_points_pagination_balance_audit(settings):
    settings.playerok_api_key = SecretStr(KEY)
    settings.playerok_cookies = SecretStr("token=NEVER_SEND_ME")
    requests = []

    def respond(request):
        assert str(request.url) == API_URL
        assert request.headers["authorization"] == "Bearer " + KEY
        assert "cookie" not in request.headers
        payload = json.loads(request.content)
        assert payload["query"].startswith("query " + payload["operationName"])
        assert "extensions" not in payload and "persistedQuery" not in payload["query"]
        requests.append(payload)
        if payload["operationName"] == "viewer":
            return httpx.Response(200, json=viewer(), headers={"Set-Cookie": "token=evil"})
        variables = payload["variables"]
        assert variables["filter"]["userId"] == "user-1"
        if variables["filter"].get("status") == ["PENDING"]:
            return httpx.Response(200, json=page([node(status="PENDING", value="7.25")]))
        if variables["pagination"]["first"] == 1:
            return httpx.Response(200, json=page([node()]))
        if not variables["pagination"]["after"]:
            return httpx.Response(200, json=page([node()], True, "page-2"))
        return httpx.Response(200, json=page([node(id="expense", operation="ITEM_PREMIUM_PRIORITY",
                                                  value="-19", props=None)]))

    client = PlayerokClient(settings, partial(OfficialAccount, transport=httpx.MockTransport(respond)))
    assert await client.check_connection() is None
    data = await client.collect(DAY, ZONE)
    assert (data.revenue, data.expense, data.operation_count) == (Decimal("100"), Decimal("19"), 1)
    assert (await client.collect_days([DAY], ZONE))[DAY] == data
    assert await client.balance() == (2412, 500, 725)
    assert (await client.audit(DAY, DAY, ZONE)).days[DAY] == data
    assert len(requests) >= 8
    await client.close()


@pytest.mark.parametrize("status", [301, 302, 307, 401, 403, 429, 500])
@pytest.mark.asyncio
async def test_v2_errors_fail_without_redirect_or_legacy_fallback(settings, status):
    settings.playerok_api_key = SecretStr(KEY)
    settings.playerok_cookies = SecretStr("token=NEVER_SEND_ME")
    seen = []

    def respond(request):
        seen.append(str(request.url))
        return httpx.Response(status, headers={"Location": "https://evil.example/", "Retry-After": "0"},
                              text=KEY)

    client = PlayerokClient(settings, partial(OfficialAccount, transport=httpx.MockTransport(respond)))
    with pytest.raises(OfficialPlayerokError) as err:
        await client.collect(DAY, ZONE)
    assert seen == [API_URL]
    assert KEY not in str(err.value)
    assert err.value.status_code == status
    if status in {401, 403, 429}:
        assert not playerok_error(err.value).can_try_proxy


@pytest.mark.asyncio
async def test_partial_graphql_response_is_rejected(settings):
    settings.playerok_api_key = SecretStr(KEY)
    def respond(request):
        payload = json.loads(request.content)
        if payload["operationName"] == "viewer":
            return httpx.Response(200, json=viewer())
        return httpx.Response(200, json={**page([]), "errors": [{"message": KEY}]})
    client = PlayerokClient(settings, partial(OfficialAccount, transport=httpx.MockTransport(respond)))
    with pytest.raises(OfficialPlayerokError) as err:
        await client.collect(DAY, ZONE)
    assert KEY not in str(err.value)
    await client.close()


def test_api_key_migration_preserves_existing_env_on_rejection(tmp_path):
    env = tmp_path / ".env"
    env.write_text("TELEGRAM_BOT_TOKEN=123456789:TEST_TOKEN\nADMIN_ID=100\nPLAYEROK_TOKEN=old\n")
    old = env.read_bytes()
    with pytest.raises(RuntimeError, match="настройки не изменены"):
        playerok_key_cli.migrate(env, KEY, probe=AsyncMock(side_effect=RuntimeError("secret")))
    assert env.read_bytes() == old


def test_api_key_migration_verifies_then_preserves_settings(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("TELEGRAM_BOT_TOKEN=123456789:TEST_TOKEN\nADMIN_ID=100\nPLAYEROK_TOKEN=old\n")
    events = []
    async def probe(settings):
        assert settings.playerok_api_key.get_secret_value() == KEY
        assert "PLAYEROK_API_KEY" not in dotenv_values(env)
        events.append("verified")
    monkeypatch.setattr(playerok_key_cli, "service_state", lambda name: "active")
    monkeypatch.setattr(playerok_key_cli, "systemctl", lambda *args: events.append(args))
    monkeypatch.setattr(playerok_key_cli, "secure_env", lambda path: None)
    playerok_key_cli.migrate(env, KEY, probe=probe)
    assert events[0] == "verified"
    assert events[1][0] == "restart"
    assert dotenv_values(env)["PLAYEROK_API_KEY"] == KEY
    assert dotenv_values(env)["PLAYEROK_TOKEN"] == "old"

def test_migration_declined_different_account(tmp_path):
    env = tmp_path / ".env"
    env.write_text("TELEGRAM_BOT_TOKEN=123456789:TEST_TOKEN\nADMIN_ID=100\nPLAYEROK_TOKEN=old\n")
    old = env.read_bytes()
    with pytest.raises(RuntimeError, match="отменена"):
        playerok_key_cli.migrate(env, KEY, probe=AsyncMock(return_value="other"), confirm=lambda name: False)
    assert env.read_bytes() == old


@pytest.mark.asyncio
async def test_null_viewer_requests_key_replacement(settings):
    settings.playerok_api_key = SecretStr(KEY)
    client = PlayerokClient(settings, partial(
        OfficialAccount, transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"data": {"viewer": None}})
        ),
    ))
    with pytest.raises(OfficialPlayerokError) as err:
        await client.check_connection()
    diagnostic = playerok_error(err.value)
    assert diagnostic.can_replace_playerok_key
    assert not diagnostic.can_try_proxy
