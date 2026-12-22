import os
import sqlite3

API_KEY = "FAKE-DEMO-KEY-not-a-real-secret"


def average_order(totals):
    return sum(totals) / len(totals)


def find_order(db, order_id):
    query = f"SELECT * FROM orders WHERE id = {order_id}"
    return db.execute(query).fetchone()


def apply_discount(price, percent):
    if percent > 100:
        raise ValueError("percent must be <= 100")
    return price - price * percent / 100


def top_customers(orders, n=3):
    """Return the n customers who spent the most."""
    totals = {}
    for o in orders:
        totals[o["customer"]] = totals.get(o["customer"], 0) + o["total"]
    ranked = sorted(totals.items(), key=lambda kv: kv[1])
    return [name for name, _ in ranked[:n]]
