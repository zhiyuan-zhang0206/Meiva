from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from pydantic import TypeAdapter

from .config import DEFAULT_EXTRA_PATH
from .contracts import (
    ActivateSpec,
    Clock,
    DeployResult,
    HealthProbe,
    HostLayout,
    Monotonic,
    Sleep,
    SubprocessRunner,
    UrlProbe,
)
from .deploy_prune import PruneFn, prune_superseded, run_post_active_prune
from .deploy_timings import (
    EchoSink,
    StageRecorder,
    configure_deploy_logging,
    install_otlp_exporter_if_configured,
)
from .fs_ops import (
    default_health_probe,
    default_probe_url,
    default_run_subprocess,
    read_symlink_target,
    write_deploy_status,
)
from .launchd import bootout_launchd_agent
from .node_deploy import CoreNodeDeployer
from .web_deploy import CoreWebDeployer

_log = logging.getLogger(__name__)


def _component_dict(
    *,
    component: str,
    status: str,
    ok: bool,
    release_id: str | None = None,
    previous_target: str | None = None,
    rolled_back: bool = False,
    message: str = "",
) -> dict[str, object]:
    return {
        "component": component,
        "status": status,
        "ok": ok,
        "release_id": release_id,
        "previous_target": previous_target,
        "rolled_back": rolled_back,
        "message": message,
    }


def _run_backend_leg(
    spec: ActivateSpec,
    *,
    layout: HostLayout,
    clock: Clock,
    monotonic: Monotonic,
    sleep: Sleep,
    run_subprocess: SubprocessRunner,
    probe_health: HealthProbe,
    probe_url: UrlProbe,
    recorder: StageRecorder,
) -> tuple[DeployResult | None, dict[str, object]]:
    deployer = CoreNodeDeployer(
        home=layout.host_home,
        config_path=Path(spec.config_path),
        user_home=Path(spec.user_home),
        port=spec.port,
        browser_port=spec.browser_port,
        label=spec.host_label,
        uid=spec.uid,
        clock=clock,
        monotonic=monotonic,
        sleep=sleep,
        run_subprocess=run_subprocess,
        probe_url=probe_url,
        probe_health=probe_health,
        backup_host_db=spec.backup_host_db,
        darwin=spec.darwin,
        stage_scope=recorder.stage,
    )
    prior = read_symlink_target(layout.current_link)
    try:
        res = deployer.activate(
            spec.release_id,
            drain_timeout_s=spec.drain_timeout_s,
            health_timeout_s=spec.health_timeout_s,
            force=spec.force,
            expected_sha=spec.commit_sha,
            write_status=False,
        )
        return res, _component_dict(
            component="backend",
            status=res.status,
            ok=True,
            release_id=spec.release_id,
            previous_target=res.previous_target,
            message=res.message,
        )
    except Exception as exc:
        rolled_back = "rolled back" in str(exc).lower()
        return None, _component_dict(
            component="backend",
            status="rolled_back" if rolled_back else "failed",
            ok=False,
            release_id=spec.release_id,
            previous_target=str(prior) if prior else None,
            rolled_back=rolled_back,
            message=str(exc),
        )


def _web_deployer(
    spec: ActivateSpec,
    *,
    layout: HostLayout,
    clock: Clock,
    monotonic: Monotonic,
    sleep: Sleep,
    run_subprocess: SubprocessRunner,
    probe_url: UrlProbe,
    recorder: StageRecorder,
) -> CoreWebDeployer:
    if spec.web_label is None:
        raise ValueError("web_label is not configured")
    return CoreWebDeployer(
        home=layout.host_home,
        user_home=Path(spec.user_home),
        clock=clock,
        monotonic=monotonic,
        sleep=sleep,
        uid=spec.uid,
        port=spec.web_port,
        gateway_port=spec.browser_port or 8280,
        label=spec.web_label,
        run_subprocess=run_subprocess,
        probe_url=probe_url,
        stage_scope=recorder.stage,
    )


def _run_web_leg(
    spec: ActivateSpec,
    *,
    layout: HostLayout,
    clock: Clock,
    monotonic: Monotonic,
    sleep: Sleep,
    run_subprocess: SubprocessRunner,
    probe_url: UrlProbe,
    recorder: StageRecorder,
) -> dict[str, object]:
    if spec.web_label is None:
        return _component_dict(
            component="web",
            status="skipped",
            ok=True,
            message="web_label is not configured",
        )
    deployer = _web_deployer(
        spec,
        layout=layout,
        clock=clock,
        monotonic=monotonic,
        sleep=sleep,
        run_subprocess=run_subprocess,
        probe_url=probe_url,
        recorder=recorder,
    )
    prior = read_symlink_target(layout.web_current_link)
    try:
        with recorder.stage("web_activate", skipped_unchanged=spec.web_unchanged):
            res = (
                deployer.reuse_active(spec.release_id, health_timeout_s=spec.web_health_timeout_s)
                if spec.web_unchanged
                else deployer.activate(
                    spec.release_id,
                    health_timeout_s=spec.web_health_timeout_s,
                    write_status=False,
                )
            )
        info = _component_dict(
            component="web",
            status=res.status,
            ok=True,
            release_id=spec.release_id,
            previous_target=res.previous_target,
            message=res.message,
        )
        info["skipped_unchanged"] = spec.web_unchanged
        return info
    except Exception as exc:
        rolled_back = "rolled back" in str(exc).lower()
        return _component_dict(
            component="web",
            status="rolled_back" if rolled_back else "failed",
            ok=False,
            release_id=spec.release_id,
            previous_target=str(prior) if prior else None,
            rolled_back=rolled_back,
            message=str(exc),
        )


def _compensate_web(
    spec: ActivateSpec,
    web_info: dict[str, object],
    *,
    layout: HostLayout,
    clock: Clock,
    monotonic: Monotonic,
    sleep: Sleep,
    run_subprocess: SubprocessRunner,
    probe_url: UrlProbe,
    recorder: StageRecorder,
) -> dict[str, object]:
    """Undo a web switch that ran concurrently with a backend leg that then failed."""
    if not web_info["ok"] or web_info.get("skipped_unchanged") or web_info["status"] != "active":
        return web_info
    deployer = _web_deployer(
        spec,
        layout=layout,
        clock=clock,
        monotonic=monotonic,
        sleep=sleep,
        run_subprocess=run_subprocess,
        probe_url=probe_url,
        recorder=recorder,
    )
    try:
        with recorder.stage("web_compensate"):
            _ = deployer.rollback(health_timeout_s=spec.web_health_timeout_s)
    except Exception as exc:
        return _component_dict(
            component="web",
            status="failed",
            ok=False,
            release_id=spec.release_id,
            message=f"Backend rollout failed and web rollback also failed: {exc}",
        )
    return _component_dict(
        component="web",
        status="rolled_back",
        ok=True,
        release_id=spec.release_id,
        rolled_back=True,
        message="Rolled back web because backend rollout failed",
    )


def _run_legs(
    spec: ActivateSpec,
    *,
    layout: HostLayout,
    clock: Clock,
    monotonic: Monotonic,
    sleep: Sleep,
    run_subprocess: SubprocessRunner,
    probe_health: HealthProbe,
    probe_url: UrlProbe,
    recorder: StageRecorder,
) -> tuple[DeployResult | None, dict[str, object] | None, dict[str, object] | None]:
    """Run the backend and web legs concurrently; they restart independent launchd services."""

    def backend_leg() -> tuple[DeployResult | None, dict[str, object]]:
        return _run_backend_leg(
            spec,
            layout=layout,
            clock=clock,
            monotonic=monotonic,
            sleep=sleep,
            run_subprocess=run_subprocess,
            probe_health=probe_health,
            probe_url=probe_url,
            recorder=recorder,
        )

    def web_leg() -> dict[str, object]:
        return _run_web_leg(
            spec,
            layout=layout,
            clock=clock,
            monotonic=monotonic,
            sleep=sleep,
            run_subprocess=run_subprocess,
            probe_url=probe_url,
            recorder=recorder,
        )

    backend_res: DeployResult | None = None
    backend_info: dict[str, object] | None = None
    web_info: dict[str, object] | None = None
    with ThreadPoolExecutor(max_workers=2) as pool:
        backend_future = pool.submit(backend_leg) if "backend" in spec.components else None
        web_future = pool.submit(web_leg) if "web" in spec.components else None
        if backend_future is not None:
            backend_res, backend_info = backend_future.result()
        if web_future is not None:
            web_info = web_future.result()
    if backend_info is not None and not backend_info["ok"] and web_info is not None:
        web_info = _compensate_web(
            spec,
            web_info,
            layout=layout,
            clock=clock,
            monotonic=monotonic,
            sleep=sleep,
            run_subprocess=run_subprocess,
            probe_url=probe_url,
            recorder=recorder,
        )
    return backend_res, backend_info, web_info


def _failure_summary(
    release_id: str,
    infos: tuple[dict[str, object] | None, ...],
) -> tuple[str, str]:
    rolled = any(info is not None and bool(info["rolled_back"]) for info in infos)
    status = "rolled_back" if rolled else "failed"
    failures = [str(info["message"]) for info in infos if info is not None and not info["ok"]]
    message = "; ".join(failures) or f"Release {release_id} activation failed"
    return status, message


def _summarize_update(
    spec: ActivateSpec,
    layout: HostLayout,
    backend_res: DeployResult | None,
    backend_info: dict[str, object] | None,
    web_info: dict[str, object] | None,
) -> tuple[bool, DeployResult]:
    infos = (backend_info, web_info)
    all_ok = all(info is None or bool(info["ok"]) for info in infos)
    if all_ok:
        final_status = "active"
        final_message = f"Activated {', '.join(spec.components)} for release {spec.release_id}"
    else:
        final_status, final_message = _failure_summary(spec.release_id, infos)

    cur = read_symlink_target(layout.current_link)
    prev = read_symlink_target(layout.previous_link)
    result = DeployResult(
        release_id=spec.release_id,
        status=final_status,
        current_target=str(cur) if cur else None,
        previous_target=str(prev) if prev else None,
        backup_dir=backend_res.backup_dir if backend_res is not None else None,
        message=final_message,
    )
    return all_ok, result


def run_transient_update(
    spec: ActivateSpec,
    *,
    clock: Clock,
    monotonic: Monotonic,
    sleep: Sleep,
    run_subprocess: SubprocessRunner = default_run_subprocess,
    probe_health: HealthProbe = default_health_probe,
    probe_url: UrlProbe = default_probe_url,
    spec_path: Path | None = None,
    echo: EchoSink | None = None,
    prune: PruneFn = prune_superseded,
) -> DeployResult:
    layout = HostLayout(Path(spec.host_home).resolve())
    status_path = layout.deploy_runs_dir / f"{spec.release_id}.json"
    plist_path = Path(spec.plist_path)
    recorder = StageRecorder(
        release_id=spec.release_id,
        leg="activate",
        clock=clock,
        monotonic=monotonic,
        status_path=status_path,
        echo=echo,
    )
    cur = read_symlink_target(layout.current_link)
    prev = read_symlink_target(layout.previous_link)
    write_deploy_status(
        status_path,
        DeployResult(
            release_id=spec.release_id,
            status="activating",
            current_target=str(cur) if cur else None,
            previous_target=str(prev) if prev else None,
            backup_dir=None,
            message=f"Activating {', '.join(spec.components)} for release {spec.release_id}",
        ),
        now=clock(),
        extra={"commit_sha": spec.commit_sha, "components": list(spec.components)},
    )

    try:
        backend_res, backend_info, web_info = _run_legs(
            spec,
            layout=layout,
            clock=clock,
            monotonic=monotonic,
            sleep=sleep,
            run_subprocess=run_subprocess,
            probe_health=probe_health,
            probe_url=probe_url,
            recorder=recorder,
        )
        all_ok, final_result = _summarize_update(spec, layout, backend_res, backend_info, web_info)
        # Health checks have passed: publish the terminal status before any cleanup runs so the
        # controller stops polling now. Pruning old releases happens afterwards.
        recorder.flush()
        write_deploy_status(
            status_path,
            final_result,
            now=clock(),
            extra={
                "commit_sha": spec.commit_sha,
                "components": list(spec.components),
                "ok": all_ok,
                "prune_pending": all_ok,
                **({"backend": backend_info} if backend_info is not None else {}),
                **({"web": web_info} if web_info is not None else {}),
            },
        )
        if all_ok:
            run_post_active_prune(
                spec, layout, recorder=recorder, status_path=status_path, prune=prune
            )
        return final_result
    finally:
        plist_path.unlink(missing_ok=True)
        if spec_path is not None:
            spec_path.unlink(missing_ok=True)
        _ = bootout_launchd_agent(
            uid=spec.uid,
            label=spec.deploy_label,
            run_subprocess=run_subprocess,
        )


_ACTIVATE_SPEC_ADAPTER = TypeAdapter(ActivateSpec)


def load_activate_spec(spec_path: Path) -> ActivateSpec:
    return _ACTIVATE_SPEC_ADAPTER.validate_json(spec_path.read_bytes())


def write_activate_spec(spec_path: Path, spec: ActivateSpec) -> None:
    from .fs_ops import write_text_atomic

    payload = asdict(spec)
    payload["components"] = list(spec.components)
    write_text_atomic(spec_path, json.dumps(payload, indent=2) + "\n", mode=0o600)


class _UpdaterArgs(argparse.Namespace):
    spec: Path


def _echo_event(line: str) -> None:
    _ = sys.stdout.write(line + "\n")
    _ = sys.stdout.flush()


def main(argv: Sequence[str]) -> int:
    configure_deploy_logging()
    parser = argparse.ArgumentParser(description="Transient launchd release updater.")
    _ = parser.add_argument("--spec", type=Path, required=True)
    args = _UpdaterArgs()
    _ = parser.parse_args(list(argv), namespace=args)

    # Ensure minimal environment fallback is set without mutating external settings.
    _ = os.environ.setdefault("PATH", DEFAULT_EXTRA_PATH)
    flush_telemetry = install_otlp_exporter_if_configured(os.environ)
    spec = load_activate_spec(args.spec)
    try:
        result = run_transient_update(
            spec,
            clock=lambda: datetime.now(UTC),
            monotonic=time.monotonic,
            sleep=time.sleep,
            spec_path=args.spec,
            echo=_echo_event,
        )
    finally:
        flush_telemetry()
    _ = sys.stdout.write(json.dumps(asdict(result), indent=2) + "\n")
    return 0 if result.status == "active" else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
