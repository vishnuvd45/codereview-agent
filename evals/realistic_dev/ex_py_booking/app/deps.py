"""Request-scoped dependencies."""
import os

from fastapi import Depends, HTTPException, Request
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.models import Customer

engine = create_engine(os.environ.get("DATABASE_URL", "sqlite://"), pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine)


def get_db():
    with SessionLocal() as session:
        yield session


def get_current_customer(request: Request, db: Session = Depends(get_db)) -> Customer:
    """SessionMiddleware has already verified the signed cookie."""
    customer_id = request.session.get("customer_id")
    customer = db.get(Customer, customer_id) if customer_id else None
    if customer is None:
        raise HTTPException(status_code=401, detail="Sign in first")
    return customer
