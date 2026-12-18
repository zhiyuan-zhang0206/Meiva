# Grafana alerts have no receiver

Decision (2026-12-18):

- Grafana keeps evaluating the shipped alert rules (`provisioning/alerting/rules.yml`); their state is
  read in the Grafana UI (alert list, Active notifications, alerting history). Meiva provisions no
  contact point and no notification policy, so Grafana's own default policy applies.
- Deleted: the `meiva-alerts-webhook` contact point and its policy, the site policy override
  (`$MEIVA_HOME/lgtm/alerting/contact.yml`, its validator and the `contact.agent.example.yml` agent
  receiver sample), the `MEIVA_ALERTS_WEBHOOK_URL` and `MEIVA_ALERTS_WEBHOOK_TOKEN` values in the
  rendered Grafana environment, the `MEIVA_ALERTS_WEBHOOK_TOKEN` setting, the gateway-address
  derivation of the webhook target and its not-configured fallback target, and the stale `FiringAlerts`
  web schema of the retired `GET /api/alerts/firing` badge read.
- `provisioning/alerting/contact.yml` is a tombstone file: `resetPolicies: [1]` and
  `deleteContactPoints` for `meiva-alerts-webhook`, `meiva-agent-webhook` and the earlier
  `meiva-alerts-telegram`. Grafana keeps a file-provisioned contact point and policy tree in its
  database after the file stops naming them, and refuses to delete a contact point a policy still
  routes to; its provisioner resets policies before it deletes contact points, so one start with this
  file removes both.

## Why

Nothing receives the webhook. The Python gateway that served `POST /api/alerts` and
`POST /api/alerts/agents/{agent_id}` is retired, and no route on `main` replaces it. The receiver was
never in real use: the default contact point existed to feed the alert-pipeline watchdog heartbeat
gauge (that watchdog rule is already retired), the agent receiver was an opt-in site policy, and the
LGTM station had no inbox message from an alert and no delivery line in the old gateway logs.
A feature with no use is deleted rather than kept configurable.

## Rejected

- **Keep the not-configured discard target** (the 2026-12-17 choice). Every notification still fails,
  on a schedule, against a contact point that names a receiver nobody intends to build.
- **Delete `contact.yml` outright.** A station that provisioned the webhook would keep it in its
  Grafana database, as a provisioned (read-only) contact point the root policy routes every alert to.
- **Provision an explicit policy on Grafana's default receiver.** It pins a policy Meiva has no
  reason to own; a reset leaves Grafana's default in place, as on a fresh instance (Grafana 13.2.3
  routes it to its built-in `empty` contact point, which has no integration).

## Consequences

- No alert notifies anyone. A notification channel, if one is wanted later, is a new decision with a
  real receiver; it is configured in Grafana, not added back as a Meiva setting.
- The reset runs on every Grafana start, so a notification policy edited in the Grafana UI is reverted
  at the next restart.
- A stale `MEIVA_ALERTS_WEBHOOK_TOKEN` in a host's `.env` is inert. It stays on the session-credential
  strip list and the test bootstrap's scrub list, as other retired secrets do.

<!-- Supersedes: the receiver parts of 2026-11-24-alertmanager-agent-receiver.md and 2026-11-24-alerts-have-one-owner-grafana.md, and the Alerts bullet of ../2026-12-17-lgtm-collector-under-host-deploy.md -->

Superseded by: [../2026-12-18-local-logs-no-central-telemetry.md](../2026-12-18-local-logs-no-central-telemetry.md) — Grafana and its alert rules are deleted; Meiva has no alert pipeline.
