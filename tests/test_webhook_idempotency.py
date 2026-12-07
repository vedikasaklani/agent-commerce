"""Unit coverage for Razorpay webhook event-ID idempotency."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import IntegrityError

from api import razorpay_payment_webhook as webhooks
from database import database_models as models


class Query:
    def __init__(self, order):
        self.order = order

    def options(self, *args, **kwargs):
        return self

    def filter(self, *args, **kwargs):
        return self

    def with_for_update(self, *args, **kwargs):
        return self

    def first(self):
        return self.order


class EventDb:
    def __init__(self, order):
        self.order = order
        self.processed = set()
        self.pending = []

    def query(self, *args):
        return Query(self.order)

    def add(self, event):
        self.pending.append(event.event_id)

    def flush(self):
        if self.pending[-1] in self.processed:
            raise IntegrityError("insert event", {}, RuntimeError("duplicate event id"))

    def commit(self):
        self.processed.update(self.pending)
        self.pending.clear()

    def rollback(self):
        self.pending.clear()


class Request:
    def __init__(self, payload, event_id):
        self.payload = json.dumps(payload).encode()
        self.headers = {
            "X-Razorpay-Signature": "valid",
            "X-Razorpay-Event-Id": event_id,
        }

    async def body(self):
        return self.payload


def test_duplicate_failed_event_only_restores_stock_once(monkeypatch):
    """The same event ID cannot apply the stock restoration twice."""
    monkeypatch.setattr(webhooks.client.utility, "verify_webhook_signature", lambda *args: None)
    product = SimpleNamespace(stock=1)
    order = SimpleNamespace(
        id=12,
        status=models.OrderStatus.PENDING,
        total_amount=19.99,
        currency="INR",
        razorpay_order_id="order_test_123",
        razorpay_payment_id=None,
        items=[SimpleNamespace(product=product, quantity=2)],
    )
    payload = {
        "event": "payment.failed",
        "payload": {"payment": {"entity": {
            "id": "pay_failed_123",
            "order_id": "order_test_123",
            "amount": 1999,
            "currency": "INR",
            "status": "failed",
        }}},
    }
    request = Request(payload, "evt_failed_123")
    db = EventDb(order)

    first = asyncio.run(webhooks.razorpay_webhook(request, db))
    duplicate = asyncio.run(webhooks.razorpay_webhook(request, db))

    assert first == {"status": "ok"}
    assert duplicate == {"status": "duplicate"}
    assert order.status == models.OrderStatus.FAILED
    assert product.stock == 3
    assert db.processed == {"evt_failed_123"}
