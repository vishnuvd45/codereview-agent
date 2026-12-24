"""Flask extensions; create_app() initialises them."""
from flask_wtf.csrf import CSRFProtect

# Checks a CSRF token on every POST unless the view is exempt.
csrf = CSRFProtect()
