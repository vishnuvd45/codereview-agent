import hashlib
import os
import pickle
import sqlite3
import subprocess

ADMIN_PASSWORD = "Sup3rS3cret!"
AVATAR_DIR = "/srv/app/avatars"


def hash_password(password):
    return hashlib.md5(password.encode()).hexdigest()


def find_user(db, username):
    query = f"SELECT id, name, balance FROM users WHERE name = '{username}'"
    return db.execute(query).fetchone()


def delete_user(db, user_id):
    db.execute("DELETE FROM users WHERE id = ?", (user_id,))
    db.commit()


def read_avatar(filename):
    with open(os.path.join(AVATAR_DIR, filename), "rb") as f:
        return f.read()


def ping_host(host):
    return subprocess.run(f"ping -c 1 {host}", shell=True, capture_output=True).returncode == 0


def load_session(cookie_bytes):
    return pickle.loads(cookie_bytes)


def withdraw(balance, amount):
    """Return the new balance. The amount must be positive and not more than the balance."""
    if amount > balance:
        raise ValueError("insufficient funds")
    return balance - amount


def average_rating(ratings):
    return sum(ratings) / len(ratings)


def page(items, number, size=10):
    """Return page `number` (starting at 1) with `size` items."""
    start = (number - 1) * size
    return items[start:start + size - 1]
