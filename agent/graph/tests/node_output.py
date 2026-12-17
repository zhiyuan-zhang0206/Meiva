from __future__ import annotations

from langchain_core.messages import AnyMessage
from langgraph.types import Command
from pydantic import TypeAdapter

from base.agents.tests.langgraph_views import command_update

_MESSAGES = TypeAdapter(list[AnyMessage])


# meiva:note
# The `messages` of a node's update, validated as the messages the graph state holds.
def messages_of[N](command: Command[N]) -> list[AnyMessage]:
    return _MESSAGES.validate_python(command_update(command)["messages"])
