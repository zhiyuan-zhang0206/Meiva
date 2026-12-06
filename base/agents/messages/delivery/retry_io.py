"""Database availability at the delivery boundary includes pool admission timeouts."""

from psycopg_pool import PoolTimeout

from base.db.errors import retryable_connection_error


def retryable_database_error(error: Exception) -> bool:
    return isinstance(error, PoolTimeout) or retryable_connection_error(error)
