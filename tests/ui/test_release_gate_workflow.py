from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[2]
_RELEASE_GATE = _REPO_ROOT / ".github" / "workflows" / "release-gate.yml"
_PROMOTE_RELEASE = _REPO_ROOT / ".github" / "workflows" / "promote-release.yml"


def _yaml(path: Path) -> dict[object, Any]:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return cast("dict[object, Any]", document)


def _step(steps: list[dict[str, Any]], name: str) -> dict[str, Any]:
    matches = [step for step in steps if step.get("name") == name]
    assert len(matches) == 1, f"expected exactly one step named {name!r}"
    return matches[0]


def test_release_gate_supports_scheduled_train_and_manual_dispatch() -> None:
    workflow = _yaml(_RELEASE_GATE)
    triggers = workflow[True]

    assert set(triggers) == {"schedule", "workflow_dispatch", "pull_request", "push"}
    assert triggers["push"] == {"branches": ["main"]}
    assert triggers["schedule"] == [{"cron": "17 */6 * * *"}]
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"verify_only", "target_ref", "version", "hotfix_of", "reason"}
    assert inputs["verify_only"] == {
        "description": "Verify this workflow's commit without publishing (main preflight)",
        "type": "boolean",
        "default": False,
    }
    assert inputs["version"]["required"] is False
    assert "pull-requests" not in workflow["permissions"]


_CHECKS = ("static-and-structure", "backend-static", "frontend", "backend", "e2e", "platform-smoke")


def test_preflight_checks_its_dispatch_commit_and_cannot_publish() -> None:
    workflow = _yaml(_RELEASE_GATE)
    jobs = workflow["jobs"]
    assert workflow["permissions"] == {"contents": "read", "actions": "read"}
    assert "Verify release tree {0}" in workflow["run-name"]
    assert "inputs.verify_only == true" in workflow["run-name"]
    assert "github.event_name != 'schedule'" in workflow["run-name"]
    assert "verify-release-{0}" in workflow["concurrency"]["group"]
    assert "'release-verify-main'" in workflow["concurrency"]["group"]
    resolve = _step(jobs["precheck"]["steps"], "Resolve target and check idle train")
    assert '"$PUBLISHES" != true' in resolve["run"]
    assert '"$GITHUB_SHA" >> "$GITHUB_OUTPUT"' in resolve["run"]
    assert "needs.precheck.outputs.publishes == 'true'" in jobs["certify"]["if"]
    lookup = _step(jobs["precheck"]["steps"], "Find a complete verification for this tree")
    assert "steps.target.outputs.source_ref == 'refs/heads/main'" in lookup["if"]


def test_only_scheduled_and_non_verify_dispatch_runs_publish() -> None:
    jobs = _yaml(_RELEASE_GATE)["jobs"]
    kind = _step(jobs["precheck"]["steps"], "Classify the run (publishes or only verifies)")
    assert '"$EVENT_NAME" = schedule' in kind["run"]
    assert '"$EVENT_NAME" = workflow_dispatch' in kind["run"]
    assert '"$VERIFY_ONLY" != true' in kind["run"]
    assert jobs["precheck"]["outputs"]["publishes"] == "${{ steps.kind.outputs.publishes }}"


def test_a_release_waits_for_the_merge_verification_and_reads_a_listing_wide_enough_for_a_day() -> (
    None
):
    lookup = _step(
        _yaml(_RELEASE_GATE)["jobs"]["precheck"]["steps"],
        "Find a complete verification for this tree",
    )["run"]
    assert "event=push&per_page=30" in lookup
    assert "evidence --pending" in lookup
    assert "deadline=$((SECONDS + 900))" in lookup
    assert "release-gate.yml/runs?branch=main&per_page=100" in lookup
    assert "event=workflow_dispatch" not in lookup


def test_every_leg_runs_on_the_commit_the_precheck_resolved_and_skips_idle_train() -> None:
    jobs = _yaml(_RELEASE_GATE)["jobs"]
    assert set(jobs) == {
        "precheck",
        "certify",
        "release-app",
        "release-android",
        "publish-client-release",
        *_CHECKS,
    }
    for name in _CHECKS:
        job = jobs[name]
        assert job["needs"] == "precheck"
        assert job["if"] == (
            "needs.precheck.outputs.skip_train != 'true' && needs.precheck.outputs.evidence_run == ''"
        )
        checkout = job["steps"][0]
        assert checkout["with"]["ref"] == "${{ needs.precheck.outputs.sha }}"
        assert checkout["with"]["persist-credentials"] is False
        assert job["container"]["image"].startswith(
            "ghcr.io/zhiyuan-zhang0206/meiva-ci-runner@sha256:"
        )
        assert job["defaults"]["run"]["shell"] == "bash"
        assert job["container"]["options"] == "--init --shm-size=2g"


def test_release_gate_splits_restore_durations_resolved_by_precheck() -> None:
    jobs = _yaml(_RELEASE_GATE)["jobs"]
    assert jobs["precheck"]["outputs"]["durations_key"] == "${{ steps.durations.outputs.key }}"
    resolve = _step(jobs["precheck"]["steps"], "Resolve the test durations")
    assert resolve["uses"] == "./.github/actions/resolve-test-durations"
    assert resolve["if"] == (
        "steps.target.outputs.skip_train != 'true' && steps.evidence.outputs.run_id == ''"
    )
    assert jobs["backend-static"]["strategy"]["matrix"]["group"] == list(range(1, 9))
    for split_leg in ("backend-static", "backend", "e2e"):
        restore = _step(jobs[split_leg]["steps"], "Restore the test durations")
        assert restore["uses"] == "./.github/actions/restore-test-durations"
        assert restore["with"]["key"] == "${{ needs.precheck.outputs.durations_key }}"


def test_precheck_validates_target_base_and_nightly_verdict() -> None:
    precheck = _yaml(_RELEASE_GATE)["jobs"]["precheck"]
    resolve = _step(precheck["steps"], "Resolve target and check idle train")
    refusal = _step(precheck["steps"], "Refuse a tree without a certified base")
    nightly = _step(precheck["steps"], "Refuse a commit whose nightly full suite was red")

    assert "scripts/host_ops/release/certify.py precheck" in resolve["run"]
    assert "scripts/host_ops/release/label.py" not in _RELEASE_GATE.read_text(encoding="utf-8")
    assert "scripts/host_ops/release/base.py" in refusal["run"]
    assert "--bootstrap-when-empty" in refusal["run"]
    assert "refresh-test-durations.yml" in nightly["run"]
    assert 'failure) echo "::error::' in nightly["run"]


def test_certify_mints_git_native_certificate_without_reverse_pr() -> None:
    jobs = _yaml(_RELEASE_GATE)["jobs"]
    certify = jobs["certify"]
    assert certify["needs"] == ["precheck", *_CHECKS]
    assert "needs.precheck.result == 'success'" in certify["if"]
    assert "skip_train != 'true'" in certify["if"]
    assert "needs.precheck.outputs.evidence_run != ''" in certify["if"]
    for name in _CHECKS:
        assert f"needs.{name}.result == 'success'" in certify["if"]
    assert certify["permissions"] == {"contents": "write"}

    mint = _step(certify["steps"], "Mint annotated release certificate")
    publish = _step(certify["steps"], "Publish release tag and channel/latest")
    assert "scripts/host_ops/release/certify.py mint" in mint["run"]
    assert "--app-manifest" in mint["run"]
    assert "--android-manifest" in mint["run"]
    assert "refs/tags/channel/latest" in publish["run"]
    assert "gh pr create" not in _RELEASE_GATE.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("tag_action", "advance_latest", "refs"),
    [
        (
            "create",
            "true",
            ["refs/tags/v2026.11.27.181410", "+refs/tags/channel/latest:refs/tags/channel/latest"],
        ),
        ("create", "false", ["refs/tags/v2026.11.27.181410"]),
        ("skip", "true", ["+refs/tags/channel/latest:refs/tags/channel/latest"]),
        ("skip", "false", []),
    ],
)
def test_release_tag_and_latest_share_one_push(
    tmp_path: Path, tag_action: str, advance_latest: str, refs: list[str]
) -> None:
    certify = _yaml(_RELEASE_GATE)["jobs"]["certify"]
    publish = _step(certify["steps"], "Publish release tag and channel/latest")
    result = subprocess.run(  # noqa: S603 -- exercise the checked-in script with a stand-in git
        [
            "bash",
            "-eo",
            "pipefail",
            "-c",
            """git() { [ "$1" = -c ] && [ "$3" = push ] || return 1; shift 3; echo "$*"; }\n"""
            + publish["run"],
        ],
        env={
            "VERSION": "v2026.11.27.181410",
            "SHA": "a" * 40,
            "TAG_ACTION": tag_action,
            "ADVANCE_LATEST": advance_latest,
            "PUSH_TOKEN": "test-token",
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    expected = [" ".join(["origin", *refs])] if refs else []
    assert result.stdout.splitlines() == expected


def test_certify_triggers_client_packaging_when_ui_app_needs_release() -> None:
    jobs = _yaml(_RELEASE_GATE)["jobs"]
    certify = jobs["certify"]
    assert certify["outputs"]["package_app"] == "${{ steps.mint.outputs.package_app }}"
    assert certify["outputs"]["package_android"] == "${{ steps.mint.outputs.package_android }}"

    app_job = jobs["release-app"]
    assert app_job["needs"] == ["precheck", "certify"]
    assert (
        app_job["if"]
        == "needs.certify.result == 'success' && needs.certify.outputs.package_app == 'true'"
    )
    assert app_job["uses"] == "./.github/workflows/release-app.yml"
    assert app_job["with"] == {
        "target_sha": "${{ needs.certify.outputs.sha }}",
        "require_signing": True,
    }
    assert app_job["secrets"] == "inherit"

    android_job = jobs["release-android"]
    assert android_job["needs"] == ["precheck", "certify"]
    assert (
        android_job["if"]
        == "needs.certify.result == 'success' && needs.certify.outputs.package_android == 'true'"
    )
    assert android_job["uses"] == "./.github/workflows/release-android.yml"
    assert android_job["with"] == {
        "target_sha": "${{ needs.certify.outputs.sha }}",
        "require_signing": True,
    }
    assert android_job["secrets"] == "inherit"


def test_cluster_release_workflows_publish_no_github_release() -> None:
    # meiva:note
    # A certified cluster release is a Git tag plus channel pointers; no consumer in this
    # repository reads a `v*` Release object, and re-creating one per train leaves empty shells
    # and takes the single `Latest` badge away from the unified client release.
    # meiva:link docs/decisions/engineering/tooling/2026-11-07-cluster-releases-stay-git-only.md
    for path, job_name in ((_RELEASE_GATE, "certify"), (_PROMOTE_RELEASE, "promote")):
        steps = _yaml(path)["jobs"][job_name]["steps"]
        assert all("gh release" not in step.get("run", "") for step in steps), path


def test_unified_release_waits_for_successful_client_builds() -> None:
    job = _yaml(_RELEASE_GATE)["jobs"]["publish-client-release"]
    assert set(job["needs"]) == {"precheck", "certify", "release-app", "release-android"}
    assert "!cancelled() && !failure()" in job["if"]
    assert (
        "needs.release-app.result == 'success' || needs.release-android.result == 'success'"
        in job["if"]
    )
    assert "needs.precheck.outputs.publishes == 'true'" in job["if"]


def test_unified_release_checks_latest_and_creates_an_immutable_release() -> None:
    steps = _yaml(_RELEASE_GATE)["jobs"]["publish-client-release"]["steps"]
    stage = _step(steps, "Stage the complete client release")
    tag = _step(steps, "Ensure the client tag identifies the certified commit")
    publish = _step(steps, "Publish the client Latest release")
    assert "scripts.host_ops.release.stage_client_release" in stage["run"]
    assert "scripts.host_ops.release.publish_client_release" in publish["run"]
    assert steps.index(stage) < steps.index(tag) < steps.index(publish)
    assert tag["env"]["GH_TOKEN"] == "${{ secrets.RELEASE_PUSH_TOKEN }}"  # noqa: S105
    assert publish["env"]["GH_TOKEN"] == "${{ github.token }}"  # noqa: S105
    assert publish["env"]["PREVIOUS_LATEST"] == "${{ steps.stage.outputs.latest }}"


def test_client_artifact_download_is_scoped_and_tag_namespaces_are_disjoint() -> None:
    workflows = _REPO_ROOT / ".github" / "workflows"
    app = _yaml(workflows / "release-app.yml")
    android = _yaml(workflows / "release-android.yml")
    assert app[True]["push"]["tags"] == ["app-v[0-9]+.[0-9]+.[0-9]+"]
    assert android[True]["push"]["tags"] == ["android-v[0-9]+.[0-9]+.[0-9]+"]
    for workflow, expected in (
        (app, {"pattern": "app-*"}),
        (android, {"name": "android-app"}),
    ):
        downloads = [
            step["with"]
            for step in workflow["jobs"]["publish-tag"]["steps"]
            if step.get("uses", "").startswith("actions/download-artifact@")
        ]
        assert len(downloads) == 1
        assert {
            key: downloads[0][key] for key in ("pattern", "name") if key in downloads[0]
        } == expected

    steps = _yaml(_RELEASE_GATE)["jobs"]["publish-client-release"]["steps"]
    downloads = [
        step for step in steps if step.get("uses", "").startswith("actions/download-artifact@")
    ]
    assert [(step["if"], step["with"]) for step in downloads] == [
        (
            "needs.release-app.result == 'success'",
            {"pattern": "app-*", "path": "artifacts", "merge-multiple": True},
        ),
        ("needs.release-android.result == 'success'", {"name": "android-app", "path": "artifacts"}),
    ]


def test_promote_workflow_verifies_certificate_and_updates_channel_stable() -> None:
    workflow = _yaml(_PROMOTE_RELEASE)
    triggers = workflow[True]
    assert set(triggers) == {"workflow_dispatch"}
    assert triggers["workflow_dispatch"]["inputs"]["version"]["required"] is True

    promote_job = workflow["jobs"]["promote"]
    verify_step = _step(
        promote_job["steps"], "Verify release certificate and update channel/stable"
    )
    push_step = _step(promote_job["steps"], "Push channel/stable")
    assert "scripts/host_ops/release/promote.py" in verify_step["run"]
    assert "refs/tags/channel/stable:refs/tags/channel/stable" in push_step["run"]
