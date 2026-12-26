"""Small read-only Playerok v2 client for analytics.

Protocol: official Playerok API-key migration guide. Field names and input
types are cross-checked against alleexxeeyy/playerok-universal's public
GraphQL queries. No SDK code copied; only fields needed by analytics.
"""
import math
import time
from types import SimpleNamespace as NS

import httpx

API_URL = "https://public-api.playerok.com/v2/graphql"
VIEWER = """query viewer {
    viewer { id username balance { available pendingIncome } }
}"""
TRANSACTIONS = """query transactions($pagination: Pagination, $filter: TransactionFilter!) {
    transactions(pagination: $pagination, filter: $filter) {
        edges { node { id operation status value createdAt completedAt props { dealId } } }
        pageInfo { hasNextPage endCursor }
    }
}"""


class OfficialPlayerokError(RuntimeError):
    def __init__(self, message, *, status_code=None):
        super().__init__(message)
        self.status_code = status_code


def require_mapping(value):
    if not isinstance(value, dict):
        raise OfficialPlayerokError("Playerok: неожиданный формат ответа API")
    return value


class OfficialAccount:
    """Compatibility facade for the existing synchronous analytics adapter."""

    def __init__(self, *, api_key, proxy=None, requests_timeout=30, transport=None):
        self._key = api_key
        self._client = httpx.Client(
            proxy=proxy, timeout=requests_timeout, transport=transport,
            follow_redirects=False, trust_env=False,
        )
        self.id = None
        self.username = None
        self.profile = None
        self._pause_until = 0.0

    def close(self):
        self._client.close()

    def _query(self, name, query, variables):
        delay = self._pause_until - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        self._client.cookies.clear()
        try:
            response = self._client.post(
                API_URL,
                headers={"Authorization": f"Bearer {self._key}", "Accept": "application/json"},
                json={"operationName": name, "query": query, "variables": variables},
            )
        except httpx.RequestError:
            raise ConnectionError("Playerok: нет соединения с официальным API") from None
        finally:
            # API-key requests never send session cookies, including cookies
            # returned by a previous response.
            self._client.cookies.clear()
        status = response.status_code
        if status == 429:
            try:
                retry = float(response.headers.get("Retry-After", "5"))
                if not math.isfinite(retry) or retry < 0:
                    retry = 5
            except ValueError:
                retry = 5
            self._pause_until = time.monotonic() + min(300, retry)
            raise OfficialPlayerokError("Playerok ограничил частоту запросов (429)", status_code=status)
        if status != 200:
            # Do not log bodies, URLs from Location, or credentials.
            raise OfficialPlayerokError(f"Playerok API: HTTP {status}", status_code=status)
        try:
            payload = require_mapping(response.json())
        except ValueError:
            raise OfficialPlayerokError("Playerok: API вернул не JSON") from None
        errors = payload.get("errors")
        if errors:
            codes = {
                str(e.get("extensions", {}).get("code", "")).upper()
                for e in errors if isinstance(e, dict) and isinstance(e.get("extensions"), dict)
            } if isinstance(errors, list) else set()
            status = 401 if codes & {"UNAUTHENTICATED", "UNAUTHORIZED"} else (
                403 if "FORBIDDEN" in codes else None
            )
            raise OfficialPlayerokError("Playerok отклонил GraphQL-запрос", status_code=status)
        data = require_mapping(payload.get("data"))
        if name == "viewer" and "viewer" in data and data["viewer"] is None:
            raise OfficialPlayerokError("Playerok отклонил API-ключ", status_code=401)
        return require_mapping(data.get(name))

    def get(self):
        viewer = self._query("viewer", VIEWER, {})
        user_id = viewer.get("id")
        if not isinstance(user_id, str) or not user_id:
            raise OfficialPlayerokError("Playerok не вернул идентификатор аккаунта")
        balance = require_mapping(viewer.get("balance"))
        if balance.get("available") is None or balance.get("pendingIncome") is None:
            raise OfficialPlayerokError("Playerok: API не вернул данные баланса")
        self.id = user_id
        self.username = viewer.get("username")
        self.profile = NS(balance=NS(available=balance["available"], pending_income=balance["pendingIncome"]))
        return self

    def get_transactions(self, count=24, after_cursor=None, operation=None, status=None):
        filters = {"userId": self.id}
        if operation:
            filters["operation"] = [getattr(operation, "name", operation)]
        if status:
            filters["status"] = [getattr(status, "name", status)]
        page = self._query(
            "transactions",
            TRANSACTIONS,
            {"pagination": {"first": count, "after": after_cursor}, "filter": filters},
        )
        edges = page.get("edges")
        info = require_mapping(page.get("pageInfo"))
        if not isinstance(edges, list) or type(info.get("hasNextPage")) is not bool:
            raise OfficialPlayerokError("Playerok: неполный ответ истории операций")
        result = []
        for edge in edges:
            node = require_mapping(require_mapping(edge).get("node"))
            if any(not isinstance(node.get(k), str) or not node[k] for k in ("id", "operation", "status", "createdAt")):
                raise OfficialPlayerokError("Playerok: неполные данные операции")
            if "completedAt" not in node or "value" not in node or "props" not in node:
                raise OfficialPlayerokError("Playerok: неполные данные операции")
            props = node["props"]
            if props is not None and (not isinstance(props, dict) or "dealId" not in props):
                raise OfficialPlayerokError("Playerok: неполные данные сделки")
            result.append(NS(
                id=node["id"], operation=node["operation"], status=node["status"],
                value=node["value"], created_at=node["createdAt"], completed_at=node["completedAt"],
                props=NS(deal_id=props.get("dealId") if props else None),
            ))
        return NS(
            transactions=result,
            page_info=NS(has_next_page=info["hasNextPage"], end_cursor=info.get("endCursor")),
        )
