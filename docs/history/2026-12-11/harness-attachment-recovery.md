# Harness attachment during session retirement

At 01:55:05 China Standard Time on December 11, a PostgreSQL owner-row lock
timeout caused a company-mini Claude Code runtime to retire. A tool still running
in that runtime failed SDK admission at 01:55:09.599, before the provider process
settled at 01:55:09.948. The bridge had revoked the local registration. The host
then opened a replacement process and an identity probe later succeeded.

Retirement continues to revoke the handle before process teardown. Extending
its lifetime until teardown would let a turn that lost its runtime keep making
SDK calls. The resumed provider transcript receives a new process and handle.
The tool error identifies the failed identity check and points to an identity
probe in the resumed harness.
