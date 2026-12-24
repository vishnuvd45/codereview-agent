"""PostgreSQL connection pool shared by the workers."""
import os

from psycopg2.pool import ThreadedConnectionPool

# getconn() raises PoolError once all connections are handed out; a connection
# goes back with putconn(), which also rolls back an open transaction.
pool = ThreadedConnectionPool(1, 10, dsn=os.environ["DATABASE_URL"])
