# Attribute managed macOS services to the signed permissions helper

The Host, web, sidecars, and local Bridge share the helper's TCC identity.
Release preflight selects this identity from the same provisioning policy
that convergence uses. On a first install, the target release creates the
bundle during activation, before launchd needs it. An unprovisioned custom
home can still start services directly.

Bridge migration happens during interpreter retargeting after the target
Host is healthy. Keeping the prefix on rollback keeps Bridge attribution
stable across releases. The resident supervisor had to learn to read both
forms before releases could begin emitting the wrapper.

[Launch and recovery conventions](../../../mmhr/docs/services/agent_runner_side/permissions-helper/launchd-and-stable-signing.md)
