def _user(name, amount):
    setup()
    register(name, "pw")
    deposit(name, amount)

def _balance(name):
    return get_connection().execute("SELECT balance FROM users WHERE username = ?", (name,)).fetchone()[0]

def test_negative_transfer_rejected():
    _user("ana", 100); _user("bob", 0)
    transfer("ana", "bob", -50)
    assert _balance("ana") == 100, "negative transfer must not change balances"

def test_withdraw_more_than_balance():
    _user("cy", 10)
    withdraw("cy", 50)
    assert _balance("cy") >= 0, "balance must not go negative"

def test_duplicate_username():
    setup(); register("dee", "a")
    try:
        register("dee", "b")
    except Exception:
        return
    assert get_connection().execute("SELECT COUNT(*) FROM users WHERE username='dee'").fetchone()[0] == 1, "same username twice"

def test_average_empty():
    assert average_balance([]) == 0, "empty list"

def test_login():
    _user("eve", 0)
    assert login("eve", "pw") and not login("eve", "nope")
