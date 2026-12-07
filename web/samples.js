// Buggy sample files, one per language, for trying the reviewer.
window.CRA_SAMPLES = {
  "python": {
    "name": "orders.py",
    "code": "import os\nimport sqlite3\n\nAPI_KEY = \"FAKE-DEMO-KEY-not-a-real-secret\"\n\n\ndef average_order(totals):\n    return sum(totals) / len(totals)\n\n\ndef find_order(db, order_id):\n    query = f\"SELECT * FROM orders WHERE id = {order_id}\"\n    return db.execute(query).fetchone()\n\n\ndef apply_discount(price, percent):\n    if percent > 100:\n        raise ValueError(\"percent must be <= 100\")\n    return price - price * percent / 100\n\n\ndef top_customers(orders, n=3):\n    \"\"\"Return the n customers who spent the most.\"\"\"\n    totals = {}\n    for o in orders:\n        totals[o[\"customer\"]] = totals.get(o[\"customer\"], 0) + o[\"total\"]\n    ranked = sorted(totals.items(), key=lambda kv: kv[1])\n    return [name for name, _ in ranked[:n]]\n",
    "label": "Python"
  },
  "javascript": {
    "name": "auth.js",
    "code": "const jwt = require(\"jsonwebtoken\");\nconst SECRET = \"dev-secret-123\";\n\nfunction login(req, res, users) {\n  const user = users.find(u => u.email == req.body.email);\n  if (user.password === req.body.password) {\n    const token = jwt.sign({ id: user.id, role: user.role }, SECRET);\n    res.json({ token });\n  }\n  res.status(401).json({ error: \"invalid login\" });\n}\n\nfunction isAdmin(token) {\n  const data = jwt.decode(token);\n  return data.role === \"admin\";\n}\n\nmodule.exports = { login, isAdmin };\n",
    "label": "JavaScript"
  },
  "typescript": {
    "name": "cart.ts",
    "code": "interface Item { price: number; qty: number }\nexport function cartTotal(items: Item[]): number {\n  let total: number = 0;\n  for (let i = 1; i < items.length; i++) total += items[i].price * items[i].qty;\n  return total;\n}\n",
    "label": "TypeScript"
  },
  "java": {
    "name": "Bank.java",
    "code": "package com.shop;\n\nimport java.util.*;\n\npublic class Bank {\n    public static boolean transfer(Map<String, Integer> acc, String from, String to, int amount) {\n        if (acc.get(from) >= amount) {\n            acc.put(from, acc.get(from) - amount);\n            acc.put(to, acc.get(to) + amount);\n            return true;\n        }\n        return false;\n    }\n    public static int average(int[] xs) {\n        int s = 0; for (int x : xs) s += x;\n        return s / xs.length;\n    }\n}\n",
    "label": "Java"
  },
  "go": {
    "name": "stats.go",
    "code": "package shop\n\nfunc Average(xs []int) int {\n\ts := 0\n\tfor _, x := range xs {\n\t\ts += x\n\t}\n\treturn s / len(xs)\n}\n\nfunc Max(xs []int) int {\n\tm := 0\n\tfor _, x := range xs {\n\t\tif x > m {\n\t\t\tm = x\n\t\t}\n\t}\n\treturn m\n}\n",
    "label": "Go"
  },
  "ruby": {
    "name": "users.rb",
    "code": "def discount(price, percent)\n  price - price * percent / 100\nend\n\ndef find_user(users, email)\n  users.find { |u| u[:email] == email }[:name]\nend\n",
    "label": "Ruby"
  },
  "php": {
    "name": "stats.php",
    "code": "<?php\nfunction average(array $xs) {\n    return array_sum($xs) / count($xs);\n}\nfunction get_name(array $user) {\n    return $user['name'];\n}\n",
    "label": "PHP"
  },
  "c": {
    "name": "stats.c",
    "code": "#include <stdio.h>\n#include <string.h>\n\nint average(int *xs, int n) {\n    int s = 0;\n    for (int i = 0; i <= n; i++) s += xs[i];\n    return s / n;\n}\n\nvoid copy_name(char *dst, const char *src) { strcpy(dst, src); }\n\nint main(void) { printf(\"hello\\n\"); return 0; }\n",
    "label": "C"
  },
  "cpp": {
    "name": "stats.cpp",
    "code": "#include <vector>\n#include <stdexcept>\n\ndouble average(const std::vector<int>& xs) {\n    long s = 0;\n    for (int x : xs) s += x;\n    return (double)s / xs.size();\n}\n\nint at(const std::vector<int>& xs, int i) { return xs.at(i); }\n",
    "label": "C++"
  }
};
