# Samples

Intentionally vulnerable files for trying the reviewer. Not part of the app and not benchmark cases.

`user_service.py`: 9 planted problems + 1 trap (the parameterized `DELETE ... ?` on line 21 is safe and must not be
flagged).

| Line | Problem | Found by static tools alone |
| --- | --- | --- |
| 7 | hard-coded admin password | yes (bandit) |
| 12 | MD5 for passwords | yes (bandit) |
| 16 | SQL injection (f-string) | yes (bandit) |
| 26 | path traversal (`../` in filename) | no: needs the security agent |
| 31 | command injection (`shell=True`) | yes (bandit) |
| 35 | `pickle.loads` on a cookie | yes (bandit) |
| 40 | `withdraw` accepts a negative amount | no: needs the bug agent / a test |
| 46 | division by zero on an empty list | yes (built-in rule) |
| 52 | off-by-one: pages have 9 items, not 10 | no: needs the bug agent / a test |

```powershell
.\.venv\Scripts\python.exe cli.py samples\user_service.py --mode standard --report html --output user_review.html
```

`orders.py`: the small file from the web page (hard-coded key, SQL injection, division by zero, wrong sort direction, an
unused import). `python cli.py samples/orders.py --mode standard`
