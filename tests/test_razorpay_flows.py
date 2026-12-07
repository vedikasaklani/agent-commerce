"""Tests for Razorpay payment and webhook flows."""

import asyncio
import hashlib
import hmac
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from api import razorpay_integration as payments
from api import razorpay_payment_webhook as webhooks
from database import database_models as models


class Query:
    """Minimal query stub used by the payment tests."""

    def __init__(self, result=None, results=None):
        """Initialize query results."""
        self.result = result
        self.results = results if results is not None else []

    def join(self, *args, **kwargs):
        """Return this query stub for chained joins."""
        return self

    def options(self, *args, **kwargs):
        """Return this query stub for chained options."""
        return self

    def filter(self, *args, **kwargs):
        """Return this query stub for chained filters."""
        return self

    def with_for_update(self, *args, **kwargs):
        """Return this query stub for lock clauses."""
        return self

    def order_by(self, *args, **kwargs):
        """Return this query stub for deterministic lock ordering."""
        return self

    def one(self):
        """Return a configured row for lock-only queries."""
        return self.result

    def one_or_none(self):
        """Return an optional configured row for lock-only queries."""
        return self.result

    def first(self):
        """Return the configured first result."""
        return self.result

    def all(self):
        """Return the configured result list."""
        return self.results

    def __getitem__(self, index):
        """Return a configured result by index."""
        return self.results[index]


class Db:
    """Minimal database-session stub used by the payment tests."""

    def __init__(self, query_result=None, query_results=None, product=None, commit_fail_at=None):
        """Initialize query results and transaction counters."""
        self.query_result, self.query_results = query_result, query_results
        self.added, self.deleted = [], []
        self.commits = self.rollbacks = self.flushes = 0
        self.product = product
        self.commit_fail_at = commit_fail_at

    def query(self, *args):
        """Return a query stub."""
        if args and args[0] is models.Product:
            return Query(self.product)
        return Query(self.query_result, self.query_results)

    def add(self, value):
        """Record an added object."""
        self.added.append(value)

    def delete(self, value):
        """Record a deleted object."""
        self.deleted.append(value)

    def flush(self):
        """Assign a deterministic identifier to the new object."""
        self.flushes += 1
        if self.added:
            self.added[-1].id = 42

    def commit(self):
        """Record a committed transaction."""
        self.commits += 1
        if self.commits == self.commit_fail_at:
            raise RuntimeError("database commit failed")

    def rollback(self):
        """Record a rolled-back transaction."""
        self.rollbacks += 1

    def refresh(self, value):
        """Provide the session refresh interface."""


class BodyRequest:
    """Request stub carrying a JSON webhook body and signature."""

    def __init__(self, payload, signature="valid"):
        """Encode a payload and optionally generate its valid signature."""
        self._body = json.dumps(payload).encode()
        if signature == "valid":
            signature = hmac.new(
                webhooks.WEBHOOK_SECRET.encode(), self._body, hashlib.sha256
            ).hexdigest()
        self.headers = {} if signature is None else {"X-Razorpay-Signature": signature}

    async def body(self):
        """Return the encoded request body."""
        return self._body


def make_user():
    """Create a test user object."""
    return SimpleNamespace(id=uuid4(), email="buyer@example.com", contact="9999999999")


def make_order(status=models.OrderStatus.PENDING, total=19.99):
    """Create a test order object."""
    return SimpleNamespace(
        id=12,
        user_id=uuid4(),
        status=status,
        total_amount=total,
        currency="INR",
        razorpay_order_id="order_test_123",
        razorpay_payment_id=None,
        items=[],
    )


def test_amount_is_converted_to_paise_without_float_truncation():
    """Verify currency conversion rounds decimal values correctly."""
    assert payments.amount_to_paise(19.99) == 1999
    assert payments.amount_to_paise(1.005) == 101


def test_create_order_commits_intent_before_razorpay_and_updates_inventory(monkeypatch):
    """Commit the order and stock hold before contacting Razorpay."""
    user = make_user()
    product = SimpleNamespace(pid=1, pname="Notebook", stock=3, price=19.99)
    cart_item = SimpleNamespace(product=product, quantity=2)
    cart = SimpleNamespace(id=7)
    db = Db(query_results=[cart_item], product=product)
    created = {}

    def create(payload, **options):
        assert db.commits == 1
        assert product.stock == 1
        assert db.deleted == [cart_item]
        created.update(payload)
        created.update(options)
        return {"id": "order_test_123", "status": "created"}

    monkeypatch.setattr(payments.client.order, "create", create)
    order = payments.create_order(db, user, cart, initiated_by="agent")

    assert created["amount"] == 3998
    assert order.status == models.OrderStatus.PENDING
    assert order.razorpay_order_id == "order_test_123"
    assert product.stock == 1
    assert db.deleted == [cart_item]
    assert db.commits == 2
    assert created["receipt"] == "order_42"
    assert created["timeout"] == 10


def test_agent_order_cap_and_provider_failure_restores_stock(monkeypatch):
    """Verify order limits and provider errors release the committed stock hold."""
    user, cart = make_user(), SimpleNamespace(id=7)
    expensive = SimpleNamespace(product=SimpleNamespace(pid=1, pname="TV", stock=1, price=10001), quantity=1)
    with pytest.raises(HTTPException, match="exceeds max allowed"):
        payments.create_order(Db(query_results=[expensive]), user, cart, initiated_by="agent")

    product = SimpleNamespace(pid=1, pname="Pen", stock=1, price=10)
    cart_item = SimpleNamespace(product=product, quantity=1)
    db = Db(query_results=[cart_item], product=product)

    def fail_provider(payload, **options):
        assert db.commits == 1
        assert product.stock == 0
        raise RuntimeError("down")

    monkeypatch.setattr(payments.client.order, "create", fail_provider)
    with pytest.raises(HTTPException, match="payment provider"):
        payments.create_order(db, user, cart, initiated_by="user")
    order = db.added[0]
    assert order.status == models.OrderStatus.FAILED
    assert product.stock == 1
    assert db.commits == 2
    assert db.rollbacks == 0


def test_second_commit_failure_logs_razorpay_order_id(monkeypatch, caplog):
    """Log the external order ID when persisting PENDING fails."""
    user, cart = make_user(), SimpleNamespace(id=7)
    product = SimpleNamespace(pid=1, pname="Pen", stock=2, price=10)
    cart_item = SimpleNamespace(product=product, quantity=1)
    db = Db(query_results=[cart_item], commit_fail_at=2)
    monkeypatch.setattr(
        payments.client.order,
        "create",
        lambda payload, **options: {"id": "order_created_but_unpersisted", "status": "created"},
    )
    with pytest.raises(HTTPException) as exc:
        payments.create_order(db, user, cart, initiated_by="user")
    assert exc.value.status_code == 500
    assert "order_created_but_unpersisted" in caplog.text


def test_stale_created_order_reconciliation_releases_stock():
    """A stale unsubmitted intent fails and releases its inventory hold."""
    product = SimpleNamespace(pid=5, stock=1)
    order = SimpleNamespace(
        id=42,
        status=models.OrderStatus.CREATED,
        created_at=datetime.now() - timedelta(minutes=30),
        items=[SimpleNamespace(product_id=5, quantity=2)],
    )
    db = Db(query_results=[order], product=product)

    assert payments.reconcile_stale_created_orders(db) == 1
    assert order.status == models.OrderStatus.FAILED
    assert product.stock == 3
    assert db.commits == 1


def test_checkout_and_payment_verification_paths(monkeypatch):
    """Verify checkout creation and payment verification."""
    user, order = make_user(), make_order()
    db = Db(query_result=order)
    checkout = payments.order_payment(order.id, db, user)
    assert checkout["amount"] == 1999
    assert checkout["order_id"] == "order_test_123"

    with pytest.raises(HTTPException, match="incomplete"):
        payments.verify_order_payment(order.id, {}, db, user)

    verified = {}
    monkeypatch.setattr(payments.client.utility, "verify_payment_signature", lambda payload: verified.update(payload))
    result = payments.verify_order_payment(order.id, {
        "razorpay_order_id": order.razorpay_order_id,
        "razorpay_payment_id": "pay_test_123",
        "razorpay_signature": "valid-signature",
    }, db, user)
    assert result["status"] == "paid"
    assert verified["razorpay_payment_id"] == "pay_test_123"
    assert order.status == models.OrderStatus.PAID

    replay = payments.verify_order_payment(order.id, {
        "razorpay_order_id": order.razorpay_order_id,
        "razorpay_payment_id": "pay_test_123",
        "razorpay_signature": "valid-signature",
    }, db, user)
    assert replay == {"status": "paid", "order_id": order.id, "payment_id": "pay_test_123"}


def test_verification_rejects_a_valid_signature_for_another_order(monkeypatch):
    """Reject a signature bound to a different Razorpay order."""
    user, order = make_user(), make_order()
    db = Db(query_result=order)
    monkeypatch.setattr(payments.client.utility, "verify_payment_signature", lambda payload: None)
    with pytest.raises(HTTPException) as exc:
        payments.verify_order_payment(order.id, {
            "razorpay_order_id": "order_for_a_different_order",
            "razorpay_payment_id": "pay_test_123",
            "razorpay_signature": "valid-signature",
        }, db, user)
    assert exc.value.status_code == 400
    assert order.status == models.OrderStatus.PENDING
    assert order.razorpay_payment_id is None


@pytest.mark.parametrize("status", [models.OrderStatus.FAILED, models.OrderStatus.CANCELLED])
def test_verification_rejects_terminal_unpaid_orders(status):
    """Do not verify payment for failed or cancelled orders."""
    user, order = make_user(), make_order(status=status)
    with pytest.raises(HTTPException) as exc:
        payments.verify_order_payment(order.id, {}, Db(query_result=order), user)
    assert exc.value.status_code == 409


def test_payment_link_uses_mocked_razorpay_client(monkeypatch):
    """Verify hosted payment links use the expected order details."""
    user, order = make_user(), make_order()
    captured = {}
    monkeypatch.setattr(payments.client.payment_link, "create", lambda payload: captured.update(payload) or {"short_url": "https://rzp.io/i/test"})
    assert payments.get_payment_link(order.id, Db(query_result=order), user) == {"payment_link": "https://rzp.io/i/test"}
    assert captured["amount"] == 1999
    assert captured["reference_id"] == str(order.id)


def test_order_read_and_customer_checkout_endpoints():
    """Verify order reads and customer checkout preparation."""
    user = make_user()
    orders = [make_order(), make_order(status=models.OrderStatus.PAID)]
    assert payments.get_all_order(Db(query_results=orders), user) == orders
    assert payments.order_confirmed(Db(query_results=[orders[1]]), user) == [orders[1]]
    assert payments.get_order(orders[0].id, Db(query_results=[orders[0]]), user) == orders[0]
    assert payments.initiate_payment(orders[0].id, user, Db(query_result=orders[0]))["order_id"] == "order_test_123"


def webhook_payload(event="payment.captured", amount=1999, status="captured"):
    """Build a representative Razorpay webhook payload."""
    return {
        "event": event,
        "payload": {"payment": {"entity": {
            "order_id": "order_test_123", "id": "pay_test_123", "amount": amount,
            "currency": "INR", "status": status,
        }}},
    }


def test_webhook_marks_captured_payment_paid_and_failed_payment_restores_stock():
    """Verify captured and failed payments update order and stock state."""
    paid = make_order()
    assert asyncio.run(webhooks.razorpay_webhook(BodyRequest(webhook_payload()), Db(query_result=paid))) == {"status": "ok"}
    assert paid.status == models.OrderStatus.PAID

    product = SimpleNamespace(stock=1)
    failed = make_order()
    failed.items = [SimpleNamespace(product=product, quantity=2)]
    result = asyncio.run(webhooks.razorpay_webhook(BodyRequest(webhook_payload("payment.failed", status="failed")), Db(query_result=failed)))
    assert result == {"status": "ok"}
    assert failed.status == models.OrderStatus.FAILED
    assert product.stock == 3


@pytest.mark.parametrize("event", ["payment.captured", "payment.received", "order.paid"])
def test_all_success_webhook_event_types_mark_order_paid(event):
    """Verify every supported success event marks the order paid."""
    order = make_order()
    result = asyncio.run(webhooks.razorpay_webhook(BodyRequest(webhook_payload(event)), Db(query_result=order)))
    assert result == {"status": "ok"}
    assert order.status == models.OrderStatus.PAID


def test_webhook_ignores_malformed_unknown_and_unknown_order_payloads():
    """Verify malformed, unknown, and unmatched webhooks are ignored."""
    assert asyncio.run(webhooks.razorpay_webhook(BodyRequest({}), Db())) == {"status": "ignored"}
    assert asyncio.run(webhooks.razorpay_webhook(BodyRequest(webhook_payload("refund.created")), Db(query_result=make_order()))) == {"status": "ignored"}
    assert asyncio.run(webhooks.razorpay_webhook(BodyRequest(webhook_payload()), Db(query_result=None))) == {"status": "order_not_found"}


def test_webhook_rejects_unsigned_payloads():
    """Verify unsigned webhook requests are rejected."""
    # Security invariant: Razorpay must sign every webhook request.
    with pytest.raises(HTTPException, match="Missing signature"):
        asyncio.run(webhooks.razorpay_webhook(BodyRequest(webhook_payload(), signature=None), Db(query_result=make_order())))


def test_webhook_rejects_an_invalid_signature():
    """Verify webhook requests with invalid signatures are rejected."""
    with pytest.raises(HTTPException, match="Invalid webhook signature"):
        asyncio.run(webhooks.razorpay_webhook(BodyRequest(webhook_payload(), signature="not-valid"), Db(query_result=make_order())))
