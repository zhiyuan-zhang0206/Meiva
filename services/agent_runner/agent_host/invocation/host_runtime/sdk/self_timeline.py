from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

from base.agents.history.live_timeline import LiveTimelinePage
from base.agents.incarnation.host_sdk import HostSDKRefusal, ReadSelfTimeline, SelfTimelineRead

from ..interactions.sdk_contracts import LaunchSession, sdk_allowed


@dataclass(slots=True)
class HostSelfTimeline:
    reader: Callable[[UUID, ReadSelfTimeline], Awaitable[LiveTimelinePage]] | None = None

    async def read(
        self, launch: LaunchSession, request: ReadSelfTimeline, authorize: Callable[[], None]
    ) -> SelfTimelineRead | HostSDKRefusal:
        if not sdk_allowed(launch.disabled, "self.timeline"):
            return HostSDKRefusal(reason="unauthorized")
        if self.reader is None:
            return HostSDKRefusal(reason="unavailable")
        authorize()
        page = await self.reader(launch.agent, request)
        authorize()
        return SelfTimelineRead(page=page)
