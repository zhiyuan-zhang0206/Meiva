"""Remote observatory-station probe — run every 60s by the GATEWAY watchdog.

Lives in services/wake/heartbeat/ (not services/supervision/healthchecks/) on purpose: it is gateway-only —
the runner watchdog imports the healthcheck roster too, and a module under
services/supervision/healthchecks/ would drag the gateway-side station resolution into the runner
profile (test_gateway_consumer_guard). The watchdog resolves it by dotted string, so the
runner closure never contains it.

The GATEWAY's probe of a REMOTE observatory station (WP4, an earlier task;
docs/conventions/data/reachability-and-credentials.md). When `MEIVA_OBSERVABILITY_URL`
is empty the check is a no-op: the observatory is local and the `lgtm`
healthcheck keeps the native stack alive. When it is set, the gateway dials
the station through the reachability contract — the address the station
unit advertises in `machine_units` (`base.cluster.machines.unit_dial_url`), not a
bare connect — and authenticates with the cluster's telemetry token, exactly
like the collector relay that ships telemetry to it.

The probe is an OTLP round-trip: `POST <advertised url>/v1/traces` with an
empty `ExportTraceServiceRequest` and `Authorization: Bearer <telemetry token>`. Any
2xx counts as alive (the station's `otlp/remote` receiver authenticates and
accepts the empty batch); a connection failure, timeout, 401, or 4xx/5xx
means the station's ingress is not serving.

**Fail-open by design**: a failed probe NEVER blocks, restarts, or sheds
local business — the gateway's collector keeps buffering in its file-backed
queue and the local stack is untouched. The probe only logs a
warning (no alert: the station hosts the observability backends, so a station
that cannot ingest cannot carry its own failure signal). Every failure path is
caught and logged; main() never raises.
"""

from __future__ import annotations

import random
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

from base.clock import SYSTEM_TIMERS, Clock
from base.clock.configuration import clock_config_from_boot
from base.cluster.dataplane.direct_url import ClusterDirectUrl
from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.config import ConfigBoot
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.db.config import db_config_from_boot
from base.host.db_authority.api import read_telemetry_token
from base.host.exit_codes import hard_exit
from base.host.net.ports import SYSTEM_URL_OPENER, UrlOpener
from base.log import logger
from base.native_process.code_version import CodeVersion
from base.native_process.loaded_commit import LoadedCommit
from base.paths import meiva_home
from base.telemetry.pipeline_build import build_pipeline
from base.telemetry.process_logging import init_gateway_process
from base.telemetry.station_endpoint import (
    StationEndpointConfig,
    resolve_station_target,
    validated_observability_base,
)
from base.telemetry.station_endpoint import StationTarget as _StationTarget

# One OTLP round-trip budget. The station is a private-network peer; 5s
# covers a slow-but-healthy host while a genuinely offline host still
# refuses fast (connect refused / blackhole), mirroring the status_probe
# budget philosophy (MEIVA_STATUS_PROBE_TIMEOUT_SECONDS).
_PROBE_TIMEOUT_S = 5.0


# meiva:note
# The process's random generator, built once at its entry: the event pipeline mints its
# `service.instance.id` from it, and an identifier is not a secret, so it is a plain
# `random.Random`.
def _new_rng() -> random.Random:
    return random.Random()  # noqa: S311


# meiva:link services/wake/heartbeat/docs/station-probe.meiva.okf.md
def resolve_target(
    *, database: Callable[[], Database], config: StationEndpointConfig
) -> _StationTarget | None:
    base = validated_observability_base(config.observability_url)
    if not base:
        return None
    try:
        target = resolve_station_target(database(), base, otlp_port=config.otlp_port)
    except Exception:
        logger.bind(_no_emitter=True, component="station-healthcheck").exception(
            "station probe: cannot read the advertised station address — skipping this round (fail-open)"
        )
        return None
    if target.advertised:
        return target
    logger.bind(_no_emitter=True, component="station-healthcheck").warning(
        "station probe: MEIVA_OBSERVABILITY_URL is set but no observability-station "
        "unit advertises the OTLP ingress in machine_units (a pure station's "
        "unit_dial_url; a hybrid gateway+station unit advertises its gateway URL "
        "and is not a probe target) — probing the configured base until the "
        "station registers (reachability contract, "
        "docs/conventions/data/reachability-and-credentials.md)"
    )
    return target


# meiva:note
# Request targets come from the shared station endpoint resolver, including the
# station's own ingress advertisement.
# meiva:link services/wake/heartbeat/docs/station-probe.meiva.okf.md
def station_answers(url: str, *, token: str | None, open_url: UrlOpener) -> bool | None:
    if token is None:
        logger.bind(_no_emitter=True, component="station-healthcheck").warning(
            "station probe: no published telemetry token — cannot authenticate the probe of {}; "
            "skipping this round (fail-open)",
            url,
        )
        return None

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    req = urllib.request.Request(  # noqa: S310
        f"{url.rstrip('/')}/v1/traces",
        method="POST",
        data=b'{"resourceSpans":[]}',
        headers=headers,
    )
    try:
        with open_url(req, _PROBE_TIMEOUT_S):
            return True
    except urllib.error.HTTPError as exc:
        logger.bind(_no_emitter=True, component="station-healthcheck").warning(
            "station probe: {} answered HTTP {} — ingress not serving",
            url,
            exc.code,
        )
        return False
    except Exception:
        logger.bind(_no_emitter=True, component="station-healthcheck").opt(exception=True).warning(
            "station probe: {} unreachable", url
        )
        return False


def run(
    *,
    process_config: ConfigBoot,
    database: Callable[[], Database],
    home: Path,
    open_url: UrlOpener,
) -> None:
    config = StationEndpointConfig(
        observability_url=process_config.view.observability.observability_url,
        otlp_port=process_config.view.observability.observability_otlp_port,
    )
    target = resolve_target(database=database, config=config)
    if target is None:
        return
    ok = station_answers(target.url, token=read_telemetry_token(home), open_url=open_url)
    if ok is False:
        logger.bind(_no_emitter=True, component="station-healthcheck").warning(
            "station probe: {} did not answer a bearer OTLP probe — "
            "fail-open: local business is unaffected",
            target.url,
        )


def main(*, process_config: ConfigBoot, open_url: UrlOpener) -> None:
    image = LoadedCommit.capture()
    process_config.boot()
    machine = ConfiguredMachineIdentity(process_config)
    process_home = meiva_home().resolve()
    version = CodeVersion(image)
    gate = ProcessDbGate(version=version.get, process="station", end_process=hard_exit)

    def database() -> Database:
        return Database(
            db_config_from_boot(process_config),
            gate=gate,
            direct_url=ClusterDirectUrl(machine.host, home=process_home),
        )

    pipeline = build_pipeline(
        database=database,
        machine=machine,
        home=process_home,
        now=Clock(clock_config_from_boot(process_config), timers=SYSTEM_TIMERS).now,
        otlp_enabled=lambda: process_config.view.observability.telemetry_otlp_enabled,
        otlp_endpoint=lambda: process_config.view.observability.telemetry_otlp_endpoint,
        rng=_new_rng(),
    )
    init_gateway_process(
        name="station",
        producer=lambda: pipeline,
        machine_reader=machine.name,
        image=image,
        home=process_home,
    )
    run(
        process_config=process_config,
        database=database,
        home=process_home,
        open_url=open_url,
    )


if __name__ == "__main__":
    from base.log import prepare_process_logging

    prepare_process_logging()
    main(process_config=ConfigBoot(), open_url=SYSTEM_URL_OPENER)
