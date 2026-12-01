"""Restart signals bypass broad exception handling."""

from __future__ import annotations

import psycopg

from base.agents.incarnation.lifecycle_signals import AgentRestart
from base.cluster.machine.tests.identity import machine_identity as machine_identity


class TestLifecycleExceptions:
    def test_agent_restart_not_caught_by_except_exception(
        self,
        db_conn: psycopg.Connection,
    ) -> None:
        """AgentRestart inherits SystemExit so broad Exception handlers cannot swallow the signal."""

        def _raise() -> None:
            raise AgentRestart

        caught_by_exception = False
        try:
            try:
                _raise()
            except Exception:
                caught_by_exception = True
        except AgentRestart:
            pass
        assert not caught_by_exception
