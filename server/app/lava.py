"""Минимальный клиент Lava Business для разовых платежей.

Подписывается ровно та JSON-строка, которая уходит в API. Входящие webhook
проверяются отдельным ключом, но окончательный статус всё равно запрашивается
у Lava: одно уведомление не должно открывать платную книгу.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

log = logging.getLogger("mystory.lava")

LAVA_BASE = "https://api.lava.ru/business"
PAID = "success"
FAILED = {"fail", "expired", "refund"}


@dataclass(frozen=True)
class Created:
    invoice_id: str
    url: str


class Lava:
    def __init__(self, secret_key: str, additional_key: str, shop_id: str, timeout: float = 15) -> None:
        self._secret_key = secret_key.encode()
        self._additional_key = additional_key.encode()
        self.shop_id = shop_id
        self._timeout = timeout

    @staticmethod
    def _body(payload: dict[str, Any]) -> bytes:
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()

    def _signature(self, body: bytes) -> str:
        return hmac.new(self._secret_key, body, hashlib.sha256).hexdigest()

    async def _post(self, path: str, payload: dict[str, Any]) -> Any:
        body = self._body(payload)
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Signature": self._signature(body),
        }
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.post(f"{LAVA_BASE}{path}", content=body, headers=headers)
        try:
            result = response.json()
        except ValueError:
            result = {}
        if not response.is_success or not result.get("status_check") or result.get("data") is None:
            # Не пишем тело целиком: провайдер может вернуть пользовательские данные.
            error = str(result.get("error") or f"HTTP {response.status_code}")[:200]
            log.warning("lava_request_failed path=%s status=%s error=%s", path, response.status_code, error)
            raise RuntimeError(f"lava_api_error: {error}")
        return result["data"]

    async def create(
        self,
        order_id: str,
        amount: str,
        email: str,
        description: str,
        success_url: str,
        fail_url: str,
        hook_url: str,
    ) -> Created:
        payload: dict[str, Any] = {
            "sum": float(Decimal(amount)),
            "orderId": order_id,
            "shopId": self.shop_id,
            "hookUrl": hook_url,
            "customFields": json.dumps({"email": email}, ensure_ascii=False, separators=(",", ":")),
            "comment": description,
            "failUrl": fail_url,
            "successUrl": success_url,
            "expire": 60,
        }
        data = await self._post("/invoice/create", payload)
        if not isinstance(data, dict):
            raise RuntimeError("lava_invalid_create_response")
        invoice_id = str(data.get("id") or "")
        url = str(data.get("url") or "")
        # Текущий production create-метод возвращает числовой код 1, хотя в
        # документации ресурс описан строковым статусом created.
        if not invoice_id or not url.startswith("https://") or str(data.get("status") or "") not in {"1", "created"}:
            raise RuntimeError("lava_invalid_create_response")
        return Created(invoice_id=invoice_id, url=url)

    async def status(self, order_id: str) -> dict[str, Any]:
        data = await self._post("/invoice/status", {"shopId": self.shop_id, "orderId": order_id})
        if not isinstance(data, dict):
            raise RuntimeError("lava_invalid_status_response")
        return data

    def valid_webhook(self, body: bytes, signature: str) -> bool:
        expected = hmac.new(self._additional_key, body, hashlib.sha256).hexdigest()
        return bool(signature) and hmac.compare_digest(expected, signature.strip().lower())


def verdict(remote: dict[str, Any], order_id: str, invoice_id: str, shop_id: str, amount: str) -> str:
    """Возвращает paid/failed/pending/mismatch после строгой сверки счёта."""
    if (
        str(remote.get("order_id") or remote.get("orderId") or "") != order_id
        or str(remote.get("id") or "") != invoice_id
        or str(remote.get("shop_id") or remote.get("shopId") or "") != shop_id
    ):
        return "mismatch"
    try:
        actual = Decimal(str(remote.get("amount"))).quantize(Decimal("0.01"))
        expected = Decimal(amount).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError):
        return "mismatch"
    if actual != expected:
        return "mismatch"
    status = str(remote.get("status") or "").strip().lower()
    if status == PAID:
        return "paid"
    if status in FAILED:
        return "failed"
    return "pending"
