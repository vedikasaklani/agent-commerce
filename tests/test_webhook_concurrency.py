"""PostgreSQL concurrency coverage for duplicate Razorpay webhook delivery."""
import asyncio
import json
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from database.database_models import (
    Base, Order, OrderItem, OrderStatus, ProcessedWebhookEvent, Product, User,
)


@pytest.mark.skipif(not os.getenv("TEST_POSTGRES_URL"), reason="TEST_POSTGRES_URL is not configured")
def test_concurrent_duplicate_webhook_restores_stock_once(monkeypatch):
    """Two real Postgres sessions apply a failed event and restore stock once."""
    from api import razorpay_payment_webhook as webhooks

    url = os.environ["TEST_POSTGRES_URL"]
    if not url.startswith(("postgresql://", "postgresql+psycopg2://")):
        pytest.skip("TEST_POSTGRES_URL must point to PostgreSQL")
    engine = create_engine(url)
    try:
        Base.metadata.create_all(engine)
    except SQLAlchemyError as exc:
        engine.dispose()
        pytest.skip(f"PostgreSQL test database is unavailable: {exc}")
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    user_id = uuid4()
    product_id = int(uuid4().int % 1_000_000_000)
    event_id = f"evt_{uuid4().hex}"
    order_id = f"order_webhook_{uuid4().hex}"

    with Session() as seed:
        user = User(id=user_id, email=f"webhook-{user_id}@example.test", hashed_password="test")
        product = Product(pid=product_id, pname="Webhook item", price=19.99, stock=3)
        order = Order(
            user_id=user_id,
            status=OrderStatus.PENDING,
            total_amount=19.99,
            currency="INR",
            razorpay_order_id=order_id,
        )
        order.items = [OrderItem(product_id=product_id, quantity=2, unit_price=19.99)]
        seed.add_all([user, product, order])
        seed.commit()
        order_pk = order.id

    monkeypatch.setattr(webhooks.client.utility, "verify_webhook_signature", lambda *args: None)
    payload = json.dumps({
        "event": "payment.failed",
        "payload": {"payment": {"entity": {
            "id": "pay_failed_concurrent",
            "order_id": order_id,
            "amount": 1999,
            "currency": "INR",
            "status": "failed",
        }}},
    }).encode()

    class Request:
        headers = {"X-Razorpay-Signature": "valid", "X-Razorpay-Event-Id": event_id}

        async def body(self):
            return payload

    start_together = Barrier(2)

    def deliver():
        with Session() as db:
            start_together.wait(timeout=10)
            return asyncio.run(webhooks.razorpay_webhook(Request(), db))

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: deliver(), range(2)))

    with Session() as check:
        order = check.query(Order).filter(Order.id == order_pk).one()
        product = check.query(Product).filter(Product.pid == product_id).one()
        assert sorted(result["status"] for result in results) == ["duplicate", "ok"]
        assert order.status == OrderStatus.FAILED
        assert product.stock == 5
        assert check.query(ProcessedWebhookEvent).filter_by(event_id=event_id).count() == 1

        check.query(OrderItem).filter(OrderItem.order_id == order_pk).delete()
        check.delete(order)
        check.query(ProcessedWebhookEvent).filter_by(event_id=event_id).delete()
        check.delete(product)
        check.delete(check.query(User).filter(User.id == user_id).one())
        check.commit()
    engine.dispose()
