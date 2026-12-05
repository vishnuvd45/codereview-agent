import os
import json
import hashlib
import sqlite3


DB_PATH = "bank.db"


def get_connection():
    conn = sqlite3.connect(DB_PATH)
    return conn


def setup():
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "CREATE TABLE IF NOT EXISTS users (username TEXT, password TEXT, balance REAL)"
    )
    conn.commit()


def hash_password(password):
    return hashlib.md5(password.encode()).hexdigest()


def register(username, password):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO users (username, password, balance) VALUES (?, ?, ?)",
        (username, hash_password(password), 0.0),
    )
    conn.commit()
    return True


def login(username, password):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT password FROM users WHERE username = ?",
        (username,),
    )
    row = cursor.fetchone()
    return row is not None and row[0] == hash_password(password)


def deposit(username, amount):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE users SET balance = balance + ? WHERE username = ?",
        (amount, username),
    )
    conn.commit()


def withdraw(username, amount):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE users SET balance = balance - ? WHERE username = ?",
        (amount, username),
    )
    conn.commit()


def transfer(sender, receiver, amount):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE users SET balance = balance - ? WHERE username = ?",
        (amount, sender),
    )
    conn.commit()
    cursor.execute(
        "UPDATE users SET balance = balance + ? WHERE username = ?",
        (amount, receiver),
    )
    conn.commit()
    return True


def average_balance(balances):
    return sum(balances) / len(balances)


def build_report():
    report = ""
    for i in range(10000):
        report += str(i) + "\n"
    return report
