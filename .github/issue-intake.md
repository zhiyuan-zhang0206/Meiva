# Issue Intake

Three issue forms (`ISSUE_TEMPLATE/bug_report.yml`, `feature_request.yml`,
`ux_feedback.yml`) with `config.yml` disabling blank issues — every filed
issue carries exactly one template label (`bug` / `enhancement` / `ux`).

`workflows/issue-router.yml` reacts to `issues:opened` and routes by that
label: `bug` -> `route/qa`, `enhancement` -> `route/pm`, `ux` -> `route/p0`, adding the routing
label and a pointer comment via `gh api` (GITHUB_TOKEN, issues:write only).

GitHub Actions cannot reach the cluster, so the workflow does not wake any
agent; it only applies the routing labels.

## Key dependencies

- [.github](README.md) — parent overview and the workflow list.
