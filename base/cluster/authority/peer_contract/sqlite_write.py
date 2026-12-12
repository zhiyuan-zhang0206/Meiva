# meiva:link base/cluster/docs/peer-contract.md

from collections.abc import Generator
from contextlib import contextmanager
from sqlite3 import Connection, Error

from base.cluster.authority.peer_contract.trust import PeerContractError

__all__ = ["atomic_authority_write"]


@contextmanager
def atomic_authority_write(connection: Connection) -> Generator[None]:
    if not connection.in_transaction:
        raise PeerContractError("authority writes require an open write transaction")
    _ = connection.execute("SAVEPOINT peer_authority")
    try:
        yield
        _ = connection.execute("RELEASE peer_authority")
    except BaseException:
        if connection.in_transaction:
            try:
                _ = connection.execute("ROLLBACK TO peer_authority")
                _ = connection.execute("RELEASE peer_authority")
            except Error:
                connection.close()
                raise
        raise
