from __future__ import annotations

from base.packages.composer_commands import CommandSources


class CommandInputs:
    def __init__(self, locations: CommandSources) -> None:
        self.locations = locations
        self.source_reads = 0
        self.enabled_value = True

    def enabled(self) -> bool:
        return self.enabled_value

    def sources(self) -> CommandSources:
        self.source_reads += 1
        return self.locations
