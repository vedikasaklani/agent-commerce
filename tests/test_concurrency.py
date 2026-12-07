"""PostgreSQL concurrency coverage for cart order creation."""
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from api import razorpay_integration as payments
from database.database_models import Base, Cart, CartItem, Order, OrderItem, Product, User


@pytest.mark.skipif(not os.getenv("TEST_POSTGRES_URL"), reason="TEST_POSTGRES_URL is not configured")
def test_concurrent_order_requests_consume_one_cart_once(monkeypatch):
    """Two real Postgres sessions sharing a cart create one order and one decrement."""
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

    with Session() as seed:
        user = User(id=user_id, email=f"concurrency-{user_id}@example.test", hashed_password="test")
        product = Product(pid=product_id, pname="Concurrent item", price=10, stock=5)
        cart = Cart(user_id=user_id)
        seed.add_all([user, product, cart])
        seed.flush()
        cart_item = CartItem(cart_id=cart.id, product_id=product.pid, quantity=2)
        seed.add(cart_item)
        seed.commit()
        cart_id = cart.id

    monkeypatch.setattr(
        payments.client.order,
        "create",
        lambda payload, **options: {"id": f"order_concurrency_{uuid4().hex}", "status": "created"},
    )
    start_together = Barrier(2)

    def place_order():
        with Session() as db:
            user = db.query(User).filter(User.id == user_id).one()
            cart = db.query(Cart).filter(Cart.id == cart_id).one()
            start_together.wait(timeout=10)
            try:
                return payments.create_order(db, user, cart, initiated_by="user").id
            except HTTPException as exc:
                return exc.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: place_order(), range(2)))

    with Session() as check:
        product = check.query(Product).filter(Product.pid == product_id).one()
        orders = check.query(Order).filter(Order.user_id == user_id).all()
        assert len(orders) == 1
        assert product.stock == 3
        assert results.count(400) == 1

        for order_item in check.query(OrderItem).filter(OrderItem.order_id == orders[0].id).all():
            check.delete(order_item)
        check.delete(orders[0])
        check.delete(check.query(Cart).filter(Cart.id == cart_id).one())
        check.delete(product)
        check.delete(check.query(User).filter(User.id == user_id).one())
        check.commit()
    engine.dispose()


