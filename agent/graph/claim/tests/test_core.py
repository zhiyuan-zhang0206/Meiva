"""Legacy lifecycle control signals bypass broad exception handling."""

from __future__ import annotations

import psycopg

from base.agents.incarnation.lifecycle_signals import AgentRestart, AgentTermination
from base.cluster.machine.tests.identity import machine_identity as machine_identity


class TestLifecycleExceptions:
    def test_agent_termination_not_caught_by_except_exception(
        self,
        db_conn: psycopg.Connection,
    ) -> None:
        """AgentTermination inherits SystemExit, not Exception — the broad
        except written by the agent will not accidentally swallow lifecycle signals."""

        def _raise() -> None:
            raise AgentTermination

        caught_by_exception = False
        try:
            try:
                _raise()
            except Exception:
                caught_by_exception = True
        except AgentTermination:
            pass
        assert not caught_by_exception

    def test_agent_restart_not_caught_by_except_exception(
        self,
        db_conn: psycopg.Connection,
    ) -> None:
        """AgentRestart inherits SystemExit, not Exception — same as AgentTermination."""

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
