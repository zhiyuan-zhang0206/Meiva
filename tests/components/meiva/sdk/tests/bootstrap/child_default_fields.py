"""Print the agent settings a process its launcher delivered none to reads, as JSON."""

import json
import sys

from meiva import boot

fields = boot.default_fields()
names = ("context_file_max_chars", "message_timestamps")
json.dump({name: fields.service_field_value(name) for name in names}, sys.stdout)
