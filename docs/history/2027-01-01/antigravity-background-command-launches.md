# Antigravity background command launches

Antigravity can return a task ID to the model and complete the command after the
model replies. Its completion notice can wake a separate model turn. A
timeline that requires the command's exit to show the original tool call loses
the call at this boundary.

We chose to show the provider's launch response in the turn that requested the
command. A launch belongs to that turn as soon as the record ties its task ID to
a unique command slot. The exit result takes precedence when the same turn
contains proof of it. This lets the host publish the reply when it arrives and
keeps the later model turn focused on what happened after the wake.
