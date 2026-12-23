# Host resource diagnosis

Read this reference only for the task or mode selected by the skill entrypoint.
Run command examples from the original skill directory unless they specify
another working directory.

## Resource Oversight (the SRE loop)

There is no retained host-metrics history. Read a machine's live CPU, memory and disk with
the OS tools (`top`, `vm_stat`, `df`) on the host.

**There are no resource limits in the code, deliberately.** A saturated box
may be a runaway loop or a training job doing exactly what it was asked; which
one it is depends on machine specs and co-tenancy, which the framework cannot
know. So the user's job is judgment over the data, not enforcement of a
constant:

1. Watch the axes — error and warning volume in the host log, host utilization.
2. When something is out of band, identify the consumer before acting.
3. Then choose: investigate, interrupt the agent that is consuming it, tell the
   user, or decide the machine is legitimately busy and leave it.

When disk pressure comes from inactive agents' workspaces, the disposal playbook is [workspace-cleanup](../../workspace-cleanup/SKILL.md).
