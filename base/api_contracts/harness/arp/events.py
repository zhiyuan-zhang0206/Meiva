"""Canonical Agent Runtime Protocol event types."""

from typing import Annotated

from pydantic import Field

from base.api_contracts.harness.arp.delivery import AckSignal as AckSignal
from base.api_contracts.harness.arp.delivery import HarnessCause as HarnessCause
from base.api_contracts.harness.arp.delivery import InputInContext as InputInContext
from base.api_contracts.harness.arp.delivery import InputLost as InputLost
from base.api_contracts.harness.arp.delivery import InputReceived as InputReceived
from base.api_contracts.harness.arp.delivery import InputRejected as InputRejected
from base.api_contracts.harness.arp.delivery import InterruptConfirmed as InterruptConfirmed
from base.api_contracts.harness.arp.delivery import TurnOrigin as TurnOrigin
from base.api_contracts.harness.arp.delivery import TurnStarted as TurnStarted
from base.api_contracts.harness.arp.drafts import AssistantText as AssistantText
from base.api_contracts.harness.arp.drafts import ReasoningDelta as ReasoningDelta
from base.api_contracts.harness.arp.drafts import ReasoningText as ReasoningText
from base.api_contracts.harness.arp.drafts import TextBlockCompleted as TextBlockCompleted
from base.api_contracts.harness.arp.drafts import TextDelta as TextDelta
from base.api_contracts.harness.arp.drafts import TimelineItemAdded as TimelineItemAdded
from base.api_contracts.harness.arp.drafts import ToolProgress as ToolProgress
from base.api_contracts.harness.arp.drafts import ToolResult as ToolResult
from base.api_contracts.harness.arp.drafts import ToolUse as ToolUse
from base.api_contracts.harness.arp.drafts import command_output_text as command_output_text
from base.api_contracts.harness.arp.drafts import is_droppable as is_droppable
from base.api_contracts.harness.arp.session import CompactionFailed as CompactionFailed
from base.api_contracts.harness.arp.session import ContextCompacted as ContextCompacted
from base.api_contracts.harness.arp.session import ContextUsage as ContextUsage
from base.api_contracts.harness.arp.session import ModelCallFinished as ModelCallFinished
from base.api_contracts.harness.arp.session import ModelRerouted as ModelRerouted
from base.api_contracts.harness.arp.session import RateLimitObserved as RateLimitObserved
from base.api_contracts.harness.arp.session import SessionBound as SessionBound
from base.api_contracts.harness.arp.session import SessionClosed as SessionClosed
from base.api_contracts.harness.arp.session import SessionFailed as SessionFailed
from base.api_contracts.harness.arp.session import SessionStarted as SessionStarted
from base.api_contracts.harness.arp.session import StreamEnd as StreamEnd
from base.api_contracts.harness.arp.session import StreamEndReason as StreamEndReason
from base.api_contracts.harness.arp.session import UnsolicitedOutput as UnsolicitedOutput
from base.api_contracts.harness.arp.session import UnsolicitedSink as UnsolicitedSink
from base.api_contracts.harness.arp.session import eof_reason as eof_reason
from base.api_contracts.harness.arp.terminal import TurnCompleted as TurnCompleted
from base.api_contracts.harness.arp.terminal import TurnFaulted as TurnFaulted
from base.api_contracts.harness.arp.terminal import Usage as Usage

ArpEvent = (
    SessionStarted
    | SessionBound
    | ContextCompacted
    | ContextUsage
    | ModelCallFinished
    | ModelRerouted
    | CompactionFailed
    | RateLimitObserved
    | SessionClosed
    | SessionFailed
    | UnsolicitedOutput
    | ReasoningDelta
    | ReasoningText
    | TextDelta
    | TextBlockCompleted
    | AssistantText
    | TimelineItemAdded
    | ToolProgress
    | ToolUse
    | ToolResult
    | TurnCompleted
    | TurnFaulted
    | InputReceived
    | InputInContext
    | InputRejected
    | InputLost
    | TurnStarted
    | InterruptConfirmed
)
type TaggedArpEvent = Annotated[ArpEvent, Field(discriminator="type")]
