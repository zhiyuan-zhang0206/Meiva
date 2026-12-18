"""Completion-notice policy vocabulary shared by config and delivery readers."""

from enum import StrEnum


class CompletionNoticePolicy(StrEnum):
    """How admitted platform completions reach an agent."""

    ALL = "all"
    HOURLY = "hourly"
