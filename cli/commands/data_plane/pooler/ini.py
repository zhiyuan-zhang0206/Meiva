# meiva:note
# The pgbouncer.ini of this cluster's pooler, as a function of values.
#
# One [databases] entry maps the cluster database to the local Postgres over its owner-only
# unix socket; [pgbouncer] sets transaction pooling, SCRAM client auth against the userlist
# (always) and loopback plus reachable binds (never all interfaces), matching Postgres's
# posture. The shell reads the addresses, paths and the statement-ceiling statement and hands
# them in, so a test passes the values it wants.

from __future__ import annotations

import configparser
from dataclasses import dataclass
from typing import override

__all__ = [
    "DEFAULT_POOL_SIZE",
    "IDLE_TRANSACTION_TIMEOUT_S",
    "TRANSACTION_TIMEOUT_S",
    "IniInputs",
    "ini_can_reload",
    "listen_addresses",
    "listen_port",
    "render_ini",
]

# meiva:note
# `default_pool_size` is the real Postgres backend pool per (database, user) pair. The
# client-side cap (`max_client_conn`) is configuration, MEIVA_POOLER_MAX_CLIENT_CONN, because
# the client slot budget belongs to the whole fleet's pool maxima, not to this module.
DEFAULT_POOL_SIZE = 25

_IGNORE_STARTUP_PARAMETERS = "extra_float_digits,options"

# meiva:note
# A client that stops talking inside a transaction keeps its pooled backend's locks and xmin
# for as long as the pooler believes it alive (2026-12-11, #9642: a hung, then crashed, remote
# agent_host held 64 binding rows FOR UPDATE for 55 minutes while every `SKIP LOCKED` scan
# silently passed them over). `idle_transaction_timeout` covers a live but stuck client; the
# keepalive covers a vanished host when TCP probes go unanswered. PgBouncer starts the idle
# timer when the backend reports idle in a transaction (idle_tx). The longer transaction
# timer also covers an active backend awaiting Sync (#9670). It gives work that spans several
# statements room beyond the per-statement and idle budgets. Reloaded TCP settings apply when
# PgBouncer tunes new sockets.
IDLE_TRANSACTION_TIMEOUT_S = 300
TRANSACTION_TIMEOUT_S = 600
_TCP_KEEPIDLE_S = 60
_TCP_KEEPINTVL_S = 10
_TCP_KEEPCNT = 6


# meiva:link cli/commands/data_plane/docs/data-plane-pooler-and-stop.md
_RELOADABLE_PARAMETERS = frozenset(
    {
        "application_name_add_host",
        "autodb_idle_timeout",
        "cancel_wait_timeout",
        "client_idle_timeout",
        "client_login_timeout",
        "client_tls13_ciphers",
        "client_tls_ca_file",
        "client_tls_cert_file",
        "client_tls_ciphers",
        "client_tls_dheparams",
        "client_tls_ecdhcurve",
        "client_tls_key_file",
        "client_tls_protocols",
        "client_tls_sslmode",
        "default_pool_size",
        "dns_max_ttl",
        "dns_nxdomain_ttl",
        "dns_zone_check_period",
        "idle_transaction_timeout",
        "ignore_startup_parameters",
        "log_connections",
        "log_disconnections",
        "log_pooler_errors",
        "log_stats",
        "logfile",
        "max_client_conn",
        "max_db_client_connections",
        "max_db_connections",
        "max_packet_size",
        "max_prepared_statements",
        "max_user_client_connections",
        "max_user_connections",
        "min_pool_size",
        "peer_id",
        "pool_mode",
        "query_timeout",
        "query_wait_notify",
        "query_wait_timeout",
        "reserve_pool_size",
        "reserve_pool_timeout",
        "sbuf_loopcnt",
        "scram_iterations",
        "server_check_delay",
        "server_check_query",
        "server_connect_timeout",
        "server_fast_close",
        "server_idle_timeout",
        "server_lifetime",
        "server_login_retry",
        "server_reset_query",
        "server_reset_query_always",
        "server_round_robin",
        "server_tls13_ciphers",
        "server_tls_ca_file",
        "server_tls_cert_file",
        "server_tls_ciphers",
        "server_tls_key_file",
        "server_tls_protocols",
        "server_tls_sslmode",
        "stats_period",
        "suspend_timeout",
        "syslog",
        "syslog_facility",
        "syslog_ident",
        "tcp_defer_accept",
        "tcp_keepalive",
        "tcp_keepcnt",
        "tcp_keepidle",
        "tcp_keepintvl",
        "tcp_socket_buffer",
        "tcp_user_timeout",
        "transaction_timeout",
        "verbose",
    }
)

_RELOAD_PRESERVES_IF_OMITTED = {"client_tls13_ciphers", "server_tls13_ciphers", "verbose"}


class _CaseSensitiveIni(configparser.ConfigParser):
    @override
    def optionxform(self, optionstr: str) -> str:
        return optionstr


def ini_can_reload(current: bytes, desired: bytes) -> bool:
    def sections(body: bytes) -> dict[str, dict[str, str]]:
        parser = _CaseSensitiveIni(interpolation=None, delimiters=("=",))
        parser.read_string(body.decode())
        parsed = {name: dict(parser[name]) for name in parser.sections()}
        if parser.defaults() or any(
            "\n" in value for options in parsed.values() for value in options.values()
        ):
            raise ValueError("unsupported managed ini syntax")
        return parsed

    try:
        before, after = sections(current), sections(desired)
    except (configparser.Error, ValueError):
        return False
    old_options = before.pop("pgbouncer", None)
    new_options = after.pop("pgbouncer", None)
    if old_options is None or new_options is None or before != after:
        return False
    changed = {
        key
        for key in old_options.keys() | new_options.keys()
        if old_options.get(key) != new_options.get(key)
    }
    removed = old_options.keys() - new_options.keys()
    return changed <= _RELOADABLE_PARAMETERS and not (removed & _RELOAD_PRESERVES_IF_OMITTED)


# meiva:note
# Everything the rendered file depends on.
#
# `socket_dir` is the directory the RUNNING Postgres actually listens on (the exact
# directory the admin dial uses): a Postgres that was already up before a path-only cutover
# still serves the old name-keyed directory, and rendering the canonical one there would break
# every pooled query while admin readiness stayed green. `listen_addrs` is loopback plus the
# declared reachable address, never all interfaces. `statement_timeout_sql` is the statement
# every pooled backend runs at birth.
@dataclass(frozen=True)
class IniInputs:
    db_name: str
    pg_port: int
    socket_dir: str
    listen_addrs: tuple[str, ...]
    listen_port: int
    userlist_path: str
    logfile: str
    pidfile: str
    max_client_conn: int
    admin_user: str
    statement_timeout_sql: str
    idle_transaction_timeout_s: int = IDLE_TRANSACTION_TIMEOUT_S
    transaction_timeout_s: int = TRANSACTION_TIMEOUT_S


# meiva:note
# The pooler's configuration text.
#
# Every pooled backend is born with the statement ceiling through `connect_query`, so a query
# is bounded whichever code path the client came through: the pooler drops the libpq `options`
# startup parameter and `track_extra_parameters` cannot deliver statement_timeout (only
# GUC_REPORT parameters Postgres reports to clients can be tracked), so the connect_query SET
# is the one pooler-side path that reaches the backend.
#
# `server_reset_query = DISCARD ALL` is one unquoted statement: pgbouncer 1.25.2 runs the
# value verbatim, a quoted value was a syntax error (2026-09-02 P0, about 18M errors) and a
# multi-statement value is rejected inside the implicit transaction transaction pooling wraps
# it in. `server_reset_query_always = 0` keeps the reset to the window where a client vanished
# mid-transaction and to error returns; clean releases never run it, so a client's own dial
# and borrow SETs (the statement ceiling) survive between its transactions. always=1 was tried
# and rejected (405 ruling 2026-09-03, option B): firing after every transaction end, its
# DISCARD ALL wiped the client's SETs too. Between-transaction pollution is defended
# client-side by the baseline restore on every dial and borrow.
def render_ini(inputs: IniInputs) -> str:
    if not inputs.listen_addrs:
        raise ValueError("the pooler needs at least one listen address")
    if inputs.max_client_conn < 1:
        raise ValueError("the pooler needs a positive client cap")
    return "\n".join(
        [
            "[databases]",
            f"{inputs.db_name} = host={inputs.socket_dir} port={inputs.pg_port} "
            f"dbname={inputs.db_name} connect_query='{inputs.statement_timeout_sql}'",
            "",
            "[pgbouncer]",
            f"listen_addr = {', '.join(inputs.listen_addrs)}",
            f"listen_port = {inputs.listen_port}",
            "auth_type = scram-sha-256",
            f"auth_file = {inputs.userlist_path}",
            "pool_mode = transaction",
            "server_reset_query = DISCARD ALL",
            "server_reset_query_always = 0",
            f"max_client_conn = {inputs.max_client_conn}",
            f"default_pool_size = {DEFAULT_POOL_SIZE}",
            f"ignore_startup_parameters = {_IGNORE_STARTUP_PARAMETERS}",
            f"admin_users = {inputs.admin_user}",
            f"stats_users = {inputs.admin_user}",
            f"idle_transaction_timeout = {inputs.idle_transaction_timeout_s}",
            f"transaction_timeout = {inputs.transaction_timeout_s}",
            "tcp_keepalive = 1",
            f"tcp_keepidle = {_TCP_KEEPIDLE_S}",
            f"tcp_keepintvl = {_TCP_KEEPINTVL_S}",
            f"tcp_keepcnt = {_TCP_KEEPCNT}",
            "log_connections = 0",
            "log_disconnections = 0",
            f"logfile = {inputs.logfile}",
            f"pidfile = {inputs.pidfile}",
            "",
        ]
    )


# meiva:note
# The port a rendered pgbouncer.ini listens on. A file that names no valid port is not this
# home's pooler configuration, and the custody that reads it refuses.
def listen_port(text: str) -> int:
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(text)
        port = parser.getint("pgbouncer", "listen_port")
    except (configparser.Error, ValueError):
        raise ValueError("invalid owned PgBouncer listen port") from None
    if not 0 < port < 65536:
        raise ValueError("invalid owned PgBouncer listen port")
    return port


def listen_addresses(text: str) -> tuple[str, ...]:
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(text)
        addresses = tuple(parser["pgbouncer"]["listen_addr"].replace(",", " ").split())
        if "127.0.0.1" in addresses and not {"*", "0.0.0.0", "::"}.intersection(addresses):  # noqa: S104
            return addresses
    except (configparser.Error, KeyError, ValueError):
        raise ValueError("invalid owned PgBouncer listen addresses") from None
    raise ValueError("invalid owned PgBouncer listen addresses")
