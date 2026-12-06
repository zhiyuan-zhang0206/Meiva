# meiva:link base/db/docs/db.md

import psycopg

from base.db.protocols import RestoreAbandonedError


def retryable_connection_error(error: BaseException) -> bool:
    return (
        isinstance(error, RestoreAbandonedError)
        or (type(error) is psycopg.OperationalError and error.sqlstate is None)
        or (
            isinstance(error, psycopg.OperationalError)
            and error.sqlstate is not None
            and error.sqlstate.startswith("08")
        )
    )
