"""APIs to collaborate with razorpay payment apis"""
import logging
import os
import time
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from dotenv import load_dotenv
import razorpay
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session, contains_eager, joinedload

import database.database_models as db_mdl
from database.database import get_db
from database.database_models import CartItem, Product, User
from database.models import OrderOut, PaymentInitiate
from security import get_current_user
from utils import get_cart

load_dotenv()

customer_router = APIRouter(
    prefix="/razorpay",
    tags=["customer orders"],
)
agent_router = APIRouter(
    prefix="/razorpay/agent",
    tags=["agent orders"],
)



api_key=os.environ["razorpay_key"]
api_secret=os.environ["razorpay_secret"]
client = razorpay.Client(auth=(api_key, api_secret))
client.enable_retry(True)

MAX_AGENT_ORDER_AMOUNT = 10000
logger = logging.getLogger(__name__)


def amount_to_paise(amount: Decimal | float) -> int:
    """Convert an INR amount to paise without float truncation."""
    return int((Decimal(str(amount)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def reconcile_stale_created_orders(db: Session, older_than_minutes: int = 15) -> int:
    """Fail stale order intents and release their reserved inventory."""
    cutoff = datetime.now() - timedelta(minutes=older_than_minutes)
    stale_orders = (
        db.query(db_mdl.Order)
        .filter(
            db_mdl.Order.status == db_mdl.OrderStatus.CREATED,
            db_mdl.Order.created_at < cutoff,
        )
        .with_for_update()
        .all()
    )
    for order in stale_orders:
        quantities = {}
        for item in order.items:
            quantities[item.product_id] = quantities.get(item.product_id, 0) + item.quantity
        for product_id in sorted(quantities):
            product = (
                db.query(Product)
                .filter(Product.pid == product_id)
                .with_for_update()
                .one_or_none()
            )
            if product is not None:
                product.stock += quantities[product_id]
        order.status = db_mdl.OrderStatus.FAILED
    db.commit()
    return len(stale_orders)


def create_order(db: Session, user: User, cart: db_mdl.Cart, initiated_by: Literal["user", "agent"]):
    """Create a Razorpay order from the user's current cart."""
    db.query(db_mdl.Cart).filter(db_mdl.Cart.id == cart.id).with_for_update().one()
    query = (
        db.query(db_mdl.CartItem)
        .join(db_mdl.CartItem.product)
        .options(contains_eager(db_mdl.CartItem.product))
        .filter(db_mdl.CartItem.cart_id == cart.id)
        .order_by(Product.pid)
        .with_for_update(of=db_mdl.Product)
    )
    cart_items = query.all()

    if not cart_items:
        raise HTTPException(status_code=400, detail="Cart is empty")

    order_items = []
    total = Decimal("0")

    for cart_item in cart_items:
        product = cart_item.product
        if not product:
            raise HTTPException(status_code=404, detail=f"Product for cart item {cart_item.id} not found")
        if product.stock < cart_item.quantity:
            raise HTTPException(status_code=400, detail=f"Insufficient stock for {product.pname}")

        line_total = Decimal(str(product.price)) * cart_item.quantity
        total += line_total

        order_items.append(db_mdl.OrderItem(
            product_id=product.pid,
            quantity=cart_item.quantity,
            unit_price=product.price
        ))

    if initiated_by=="agent" and total > Decimal(str(MAX_AGENT_ORDER_AMOUNT)):
        raise HTTPException(status_code=400, detail=f"Order total ₹{total} exceeds max allowed ₹{MAX_AGENT_ORDER_AMOUNT}")
    elif total <= 0:
        raise HTTPException(status_code=400, detail="Total amount of order to be placed cannot be 0.")

    order = db_mdl.Order(
        user_id=user.id,
        total_amount=float(total),
        status=db_mdl.OrderStatus.CREATED,
        currency="INR",  # <-- ADD THIS LINE
    )
    order.items = order_items
    db.add(order)

    # Commit the order intent and stock reservation before calling Razorpay.
    db.flush()
    try:
        for cart_item in cart_items:
            cart_item.product.stock -= cart_item.quantity
            db.delete(cart_item)
        db.commit()
        db.refresh(order)
    except Exception:
        db.rollback()
        logger.exception(
            "Failed to persist order intent (user_id=%s, cart_id=%s)",
            user.id,
            cart.id,
        )
        raise HTTPException(status_code=500, detail="Could not save the order")

    try:
        response = client.order.create({
            "amount": amount_to_paise(total),
            "currency": "INR",
            "receipt": f"order_{order.id}",
            "partial_payment": False,
        }, timeout=10)
        if response.get("status") != "created":
            raise RuntimeError("Razorpay did not create the order")
    except Exception as exc:
        try:
            order.status = db_mdl.OrderStatus.FAILED
            quantities = {}
            for item in order_items:
                quantities[item.product_id] = quantities.get(item.product_id, 0) + item.quantity
            for product_id in sorted(quantities):
                product = (
                    db.query(Product)
                    .filter(Product.pid == product_id)
                    .with_for_update()
                    .one()
                )
                product.stock += quantities[product_id]
            db.commit()
        except Exception:
            db.rollback()
            logger.exception(
                "Failed to release stock after Razorpay order creation failed (order_id=%s)",
                order.id,
            )
        raise HTTPException(
            status_code=502,
            detail="Order could not be created with payment provider",
        ) from exc

    order.razorpay_order_id = response["id"]
    order.status = db_mdl.OrderStatus.PENDING
    try:
        db.commit()
        db.refresh(order)
    except Exception:
        order_id = order.id
        razorpay_order_id = response.get("id")
        db.rollback()
        logger.exception(
            "Failed to persist Razorpay order id (order_id=%s, razorpay_order_id=%s)",
            order_id,
            razorpay_order_id,
        )
        raise HTTPException(status_code=500, detail="Could not save the payment order")

    return order


@customer_router.post("/orders", response_model=OrderOut)
def create_order_human(
    cart: db_mdl.Cart = Depends(get_cart),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Create an order initiated by the customer-facing API."""
    return create_order(db, current_user, cart, initiated_by="user")

@agent_router.post("/orders", response_model=OrderOut)
def create_order_agent(
    cart: db_mdl.Cart = Depends(get_cart),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Create an order initiated by the shopping agent."""
    return create_order(db, current_user, cart, initiated_by="agent")


@customer_router.get("/order")
def get_all_order(
    db: Session = Depends(get_db), user: User = Depends(get_current_user)
):
    """Return all orders belonging to the authenticated user."""
    return db.query(db_mdl.Order).filter(db_mdl.Order.user_id == user.id).all()


@agent_router.post("/orders/confirmed")
def order_confirmed(
    db: Session = Depends(get_db), user: User = Depends(get_current_user)
):
    """Return paid orders belonging to the authenticated user."""
    return (
        db.query(db_mdl.Order)
        .filter(
            db_mdl.Order.user_id == user.id,
            db_mdl.Order.status == db_mdl.OrderStatus.PAID,
        )
        .all()
    )

@agent_router.get("/orders/{id}")
def get_order(id:int, db:Session=Depends(get_db), user:User=Depends(get_current_user)):
    """Return one order belonging to the authenticated user."""
    query=db.query(db_mdl.Order).filter(db_mdl.Order.user_id==user.id).filter(db_mdl.Order.id==id)
    return query[0]

#this returns what the frontend needs for razorpay checkout
#it also provides guardrails- cant pay for paid/ transaction in progress order.
def prepare_checkout_session(*, order: db_mdl.Order, user: User) -> dict:
    """Build the payment payload required by Razorpay Checkout."""
    if order.razorpay_payment_id:
        raise HTTPException(status_code=409, detail="A payment is already in progress for this order")
    if not order.razorpay_order_id:
        raise HTTPException(status_code=409, detail="Order has no Razorpay order id")

    return {
        "key": api_key, 
        "amount": amount_to_paise(order.total_amount),
        "currency": order.currency,
        "order_id": order.razorpay_order_id,   # Razorpay's order id, required by Checkout
        "name": "Your Store Name",
        "description": f"Order #{order.id}",
        "prefill": {
            "email": user.email,
            "contact": user.contact,
        },
        "notes": {"internal_order_id": str(order.id)},
    }

#this payment endpoint is meant for the local chatbot.
@agent_router.post("/orders/{id}/pay")
def order_payment(
    id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Prepare checkout for an agent-created pending order."""
    order = (
        db.query(db_mdl.Order)
        .filter(db_mdl.Order.id == id, db_mdl.Order.user_id == user.id)
        .first()
    )
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.status != db_mdl.OrderStatus.PENDING:
        raise HTTPException(status_code=400, detail="Order is not awaiting payment")
    return prepare_checkout_session(order=order, user=user)

#for the chat agent to confirm the order and change the js accordingly
@agent_router.post("/orders/{id}/verify")
def verify_order_payment(
    id: int,
    payload: dict,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Verify a Razorpay payment signature and mark the order paid."""
    order = (
        db.query(db_mdl.Order)
        .filter(db_mdl.Order.id == id, db_mdl.Order.user_id == user.id)
        .with_for_update()
        .first()
    )
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.status == db_mdl.OrderStatus.PAID:
        return {"status": "paid", "order_id": order.id, "payment_id": order.razorpay_payment_id}
    if order.status in (db_mdl.OrderStatus.FAILED, db_mdl.OrderStatus.CANCELLED):
        raise HTTPException(status_code=409, detail="Order is not awaiting payment")
    if order.status != db_mdl.OrderStatus.PENDING:
        raise HTTPException(status_code=409, detail="Order is not awaiting payment")

    razorpay_order_id = payload.get("razorpay_order_id")
    razorpay_payment_id = payload.get("razorpay_payment_id")
    razorpay_signature = payload.get("razorpay_signature")

    if not all([razorpay_order_id, razorpay_payment_id, razorpay_signature]):
        raise HTTPException(status_code=400, detail="Payment verification payload is incomplete")
    if razorpay_order_id != order.razorpay_order_id:
        raise HTTPException(status_code=400, detail="Payment order does not match this order")

    try:
        client.utility.verify_payment_signature({
            "razorpay_order_id": razorpay_order_id,
            "razorpay_payment_id": razorpay_payment_id,
            "razorpay_signature": razorpay_signature,
        })
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid Razorpay payment signature") from exc

    order.razorpay_payment_id = razorpay_payment_id
    order.status = db_mdl.OrderStatus.PAID
    db.commit()
    db.refresh(order)
    return {"status": "paid", "order_id": order.id, "payment_id": razorpay_payment_id}

#this payment endpoint is meant for the customer. 
@customer_router.post("/orders/{order_id}/pay")
def initiate_payment(
    order_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Prepare checkout for a customer-created pending order."""
    order = (
        db.query(db_mdl.Order)
        .filter(db_mdl.Order.id == order_id, db_mdl.Order.user_id == current_user.id)
        .first()
    )
    if not order or order.status != db_mdl.OrderStatus.PENDING:
        raise HTTPException(400, "Order not payable")
    return prepare_checkout_session(order=order, user=current_user)

#this endpoint is specifically for external agents: external agents dont need extra info for rendering
#they only need the payment link
@agent_router.post("/orders/{id}/payment-link")
def get_payment_link(
    id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Create and return a hosted payment link for a pending order."""
    order = (
        db.query(db_mdl.Order)
        .filter(db_mdl.Order.id == id, db_mdl.Order.user_id == user.id)
        .first()
    )
    if not order or order.status != db_mdl.OrderStatus.PENDING:
        raise HTTPException(400, "Order not payable")

    link_response = client.payment_link.create({
        "amount": amount_to_paise(order.total_amount),
        "currency": "INR",
        "accept_partial": False,
        "reference_id": str(order.id),
        "description": f"Order #{order.id}",
        "customer": {"email": user.email, "contact": user.contact},
        "notify": {"sms": True, "email": True},
        "reminder_enable": True,
    })
    return {"payment_link": link_response["short_url"]}