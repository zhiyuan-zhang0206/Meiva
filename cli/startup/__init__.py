# meiva:note
# What the `meiva` entry decides before it dispatches a command, as values.
#
# `entry_plan` says which verbs skip the gateway config fetch and records the launcher's process
# profile; `settings_failure` words an unconfigured home's Settings failure. The shell
# (`cli.main`) reads the environment and executes what these modules return.
