"""Grafana navigation contract against the real, native Grafana binary.

The regular test shards skip this module because the repository does not vendor
Grafana.  CI downloads the checksum-pinned 13.2.3 release and points the two
``MEIVA_TEST_GRAFANA_*`` variables at it.  No Docker daemon is involved.
"""

from __future__ import annotations

import base64
import json
import os
import random
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import pytest
import yaml

from base.host.env import port_lease
from cli.commands.observability.plans.lgtm.render import NativeRenderValues, render_config

REPO_ROOT = Path(__file__).resolve().parents[2]
NATIVE_DIR = REPO_ROOT / "deploy/lgtm/native"
RUNTIME_ENV_PATH = NATIVE_DIR / "config/runtime.env"
VERSIONS_PATH = NATIVE_DIR / "versions.yml"
DASHBOARD_DIR = REPO_ROOT / "deploy/lgtm/config/grafana/provisioning/dashboards"
PROVISIONING_DIR = REPO_ROOT / "deploy/lgtm/config/grafana/provisioning"
ALERT_RULES_PATH = PROVISIONING_DIR / "alerting/rules.yml"
CONTACT_PATH = PROVISIONING_DIR / "alerting/contact.yml"
TRACE_ID = "70d53b9c44efa6d116f9b26a950e3309"
# meiva:note
# The contact file a station provisioned before 2026-12-18, as it still sits rendered on one: the
# gateway webhook as the only receiver, the root policy on it and the retired watchdog route. The
# shipped `contact.yml` must remove all of it from the Grafana database on the next start.
RETIRED_CONTACT_YML = """\
apiVersion: 1
contactPoints:
- orgId: 1
  name: meiva-alerts-webhook
  receivers:
  - uid: meiva-alerts-webhook
    type: webhook
    disableResolveMessage: false
    settings:
      url: $__env{MEIVA_ALERTS_WEBHOOK_URL}
      httpMethod: POST
      authorization_scheme: Bearer
      authorization_credentials: $__env{MEIVA_ALERTS_WEBHOOK_TOKEN}
policies:
- orgId: 1
  receiver: meiva-alerts-webhook
  group_by:
  - alertname
  matchers: []
  group_wait: 30s
  group_interval: 5m
  repeat_interval: 4h
  routes:
  - receiver: meiva-alerts-webhook
    object_matchers:
    - - metric
      - '='
      - alert_pipeline_watchdog
    continue: false
    group_wait: 0s
    group_interval: 1m
    repeat_interval: 5m
deleteContactPoints:
- orgId: 1
  uid: meiva-alerts-telegram
"""
# meiva:note
# The receiver Grafana 13's own default notification policy names, a contact point with no
# integration: a fresh instance, and one whose policy tree was reset, routes to it.
GRAFANA_DEFAULT_RECEIVER = "empty"


def _grafana_distribution() -> tuple[Path, Path]:
    binary = os.environ.get("MEIVA_TEST_GRAFANA_BIN")
    home = os.environ.get("MEIVA_TEST_GRAFANA_HOME")
    if binary is None or home is None:
        pytest.skip(
            "set MEIVA_TEST_GRAFANA_BIN and MEIVA_TEST_GRAFANA_HOME to run the native Grafana contract"
        )
    assert binary is not None and home is not None
    return Path(binary), Path(home)


# meiva:note
# The settings `native/config/grafana.ini` and `run.sh` give a real native Grafana,
# spelled as the GF_* environment the disposable test instance reads, plus the
# placeholders the converge renders into `runtime.env` (loopback defaults, as on a
# single-box home).
_NATIVE_ENVIRONMENT = {
    "GF_AUTH_ANONYMOUS_ENABLED": "true",
    "GF_AUTH_ANONYMOUS_ORG_ROLE": "Viewer",
    "GF_USERS_ALLOW_SIGN_UP": "false",
    "GF_SECURITY_ALLOW_EMBEDDING": "true",
    "GF_SERVER_SERVE_FROM_SUB_PATH": "true",
    "GF_ANALYTICS_REPORTING_ENABLED": "false",
    "GF_ANALYTICS_CHECK_FOR_UPDATES": "false",
    "GF_PLUGINS_PREINSTALL_DISABLED": "true",
}
# meiva:note
# The values the disposable Grafana runs on: one box, loopback services. They are values, not a placeholder table -- `render_config` decides which placeholders
# exist, so a template that gains one fails here instead of being silently left as `{{NAME}}` in a
# service's environment.
_RENDER_VALUES = NativeRenderValues(
    meiva_home="/h",
    storage_dir="/h/lgtm/native/data",
    provisioning_path="/etc/grafana/provisioning",
    repo=str(REPO_ROOT),
    tempo_query_url="http://127.0.0.1:3200",
    tempo_http_port=3200,
    tempo_otlp_port=14318,
    tempo_grpc_port=9096,
    tempo_retention_hours=168,
    loki_url="http://127.0.0.1:3100",
    prometheus_url="http://127.0.0.1:9090",
    telemetry_loki_url="http://127.0.0.1:3100",
    telemetry_prometheus_url="http://127.0.0.1:9090",
    telemetry_grafana_url="http://127.0.0.1:3003",
    listen_host="127.0.0.1",
    grafana_listen_host="127.0.0.1",
    loki_port=3100,
    loki_grpc_port=9095,
    grafana_port=3003,
)


# meiva:note
# The `runtime.env` run.sh sources, rendered the way converge renders it.
def _native_runtime_environment() -> dict[str, str]:
    rendered = render_config(
        "runtime.env",
        RUNTIME_ENV_PATH.read_text(encoding="utf-8"),
        _RENDER_VALUES,
    )
    assert "{{" not in rendered, f"unfilled runtime.env placeholder:\n{rendered}"
    environment: dict[str, str] = {}
    for line in rendered.splitlines():
        if line and not line.startswith("#"):
            key, value = line.split("=", 1)
            environment[key] = value
    return environment


def _grafana_environment() -> dict[str, str]:
    return {**_NATIVE_ENVIRONMENT, **_native_runtime_environment()}


def _shipped_grafana_version() -> str:
    versions: dict[str, Any] = yaml.safe_load(VERSIONS_PATH.read_text(encoding="utf-8"))
    return str(versions["grafana"]["version"])


def _dashboard(filename: str) -> dict[str, Any]:
    return json.loads((DASHBOARD_DIR / filename).read_text(encoding="utf-8"))


def _shipped_alert_rule_uids() -> set[str]:
    document: dict[str, Any] = yaml.safe_load(ALERT_RULES_PATH.read_text(encoding="utf-8"))
    return {rule["uid"] for group in document["groups"] for rule in group["rules"]}


# meiva:note
# One port this session holds, from the host-wide lease: the number is refused to
# every other live holder on the host, so two workers — or two runs of one shard on
# one machine — cannot be given it.
def _free_port() -> int:
    return port_lease.lease_ports(1, rng=random.SystemRandom())[0]


def _request(
    url: str, *, data: bytes | None = None, headers: dict[str, str] | None = None
) -> tuple[int, str, bytes]:
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_args: object, **_kwargs: object) -> None:
            return None

    opener = urllib.request.build_opener(NoRedirect)
    request = urllib.request.Request(  # noqa: S310 - loopback URL assembled by this test
        url, data=data, headers=headers or {}
    )
    try:
        response = opener.open(request, timeout=5)
    except urllib.error.HTTPError as error:
        return error.code, error.headers.get("Location", ""), error.read()
    with response:
        return response.status, response.headers.get("Location", ""), response.read()


def _wait_until_healthy(
    base_url: str, process: subprocess.Popen[str], expected_version: str
) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if process.poll() is not None:
            stdout, _ = process.communicate()
            pytest.fail(f"Grafana exited {process.returncode} before becoming healthy:\n{stdout}")
        try:
            status, _, body = _request(f"{base_url}/api/health")
            health = json.loads(body)
            if status == 200 and health["database"] == "ok":
                assert health["version"] == expected_version
                return
        except (OSError, ValueError):
            pass
        time.sleep(0.1)
    pytest.fail("Grafana did not become healthy within 30 seconds")


def _explore_url(base_url: str, trace_target: dict[str, Any]) -> str:
    datasource = trace_target["datasource"]
    left = {
        "datasource": datasource["uid"],
        "queries": [
            {
                "datasource": datasource,
                "query": TRACE_ID,
                "queryType": trace_target["queryType"],
                "refId": trace_target["refId"],
            }
        ],
        "range": {"from": "now-1h", "to": "now"},
    }
    return f"{base_url}/explore?{urllib.parse.urlencode({'left': json.dumps(left, separators=(',', ':'))})}"


def _basic_auth_headers(user: str, password: str) -> dict[str, str]:
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


def _native_grafana_env(
    *, port: int, base_url: str, tmp_path: Path, admin_user: str, admin_password: str
) -> dict[str, str]:
    """Process env that runs the shipped Grafana settings in a disposable tmp_path instance."""
    env = os.environ.copy()
    env.update(_grafana_environment())
    env.update(
        {
            "GF_SERVER_HTTP_ADDR": "127.0.0.1",
            "GF_SERVER_HTTP_PORT": str(port),
            "GF_SERVER_ROOT_URL": f"{base_url}/",
            "GF_PATHS_DATA": str(tmp_path / "data"),
            "GF_PATHS_LOGS": str(tmp_path / "logs"),
            "GF_PATHS_PLUGINS": str(tmp_path / "plugins"),
            "GF_PATHS_PROVISIONING": str(tmp_path / "provisioning"),
            "GF_LOG_LEVEL": "error",
            "GF_LOG_MODE": "console",
            "GF_SECURITY_ADMIN_USER": admin_user,
            "GF_SECURITY_ADMIN_PASSWORD": admin_password,
        }
    )
    return env


def _start_grafana(binary: Path, home: Path, env: dict[str, str]) -> subprocess.Popen[str]:
    home = home.resolve(strict=True)
    meiva_homes = [Path.home() / ".meiva"]
    if configured := env.get("MEIVA_HOME"):
        meiva_homes.append(Path(configured).expanduser())
    if any(home.is_relative_to(path.resolve()) for path in meiva_homes) or any(
        path.name == "native" and path.parent.name == "lgtm" for path in (home, *home.parents)
    ):
        raise ValueError(f"native Grafana tests require a disposable homepath, got {home}")
    return subprocess.Popen(  # noqa: S603 - checksum-pinned test binary
        [str(binary), "server", "--homepath", str(home)],
        env={**env, "GF_PATHS_BUNDLED_PLUGINS": str(home / "data" / "plugins-bundled")},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def _stop_grafana(process: subprocess.Popen[str]) -> None:
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)


def _admin_get(base_url: str, path: str, admin_headers: dict[str, str]) -> Any:
    status, _, body = _request(f"{base_url}{path}", headers=admin_headers)
    assert status == 200, (path, status, body[:500])
    return json.loads(body)


def _assert_rules_provisioned(base_url: str, admin_headers: dict[str, str]) -> None:
    provisioned_rules: list[dict[str, Any]] = _admin_get(
        base_url, "/api/v1/provisioning/alert-rules", admin_headers
    )
    assert {rule["uid"] for rule in provisioned_rules} == _shipped_alert_rule_uids()


def _contact_point_uids(base_url: str, admin_headers: dict[str, str]) -> set[str]:
    contacts: list[dict[str, Any]] = _admin_get(
        base_url, "/api/v1/provisioning/contact-points", admin_headers
    )
    return {contact["uid"] for contact in contacts}


# meiva:note
# What the shipped tree leaves in Grafana: the rules, no Meiva receiver, and Grafana's own
# default notification policy.
def _assert_no_meiva_receiver(base_url: str, admin_headers: dict[str, str]) -> None:
    assert not {uid for uid in _contact_point_uids(base_url, admin_headers) if "meiva" in uid}
    policy: dict[str, Any] = _admin_get(base_url, "/api/v1/provisioning/policies", admin_headers)
    assert policy["receiver"] == GRAFANA_DEFAULT_RECEIVER
    assert not policy.get("routes")


def _assert_viewer_settings_and_retries(base_url: str, admin_headers: dict[str, str]) -> None:
    settings_status, _, settings_body = _request(f"{base_url}/api/frontend/settings")
    assert settings_status == 200
    settings = json.loads(settings_body)
    assert settings["viewersCanEdit"] is True
    assert settings["liveEnabled"] is False
    admin_status, _, admin_body = _request(
        f"{base_url}/api/admin/settings",
        headers=admin_headers,
    )
    assert admin_status == 200
    admin_settings = json.loads(admin_body)
    assert admin_settings["database"]["query_retries"] == "5"


def _import_shipped_dashboards_and_open_as_viewer(
    base_url: str, admin_headers: dict[str, str]
) -> None:
    # Import the one user-facing shipped dashboard into this disposable
    # instance (2026-08-23 merge: ops-main is the only shipped dashboard —
    # the URL that prompted this incident).
    for dashboard, route in ((_dashboard("meiva-ops-main.json"), "/d/meiva-ops-main/meiva-ops"),):
        import_status, _, import_body = _request(
            f"{base_url}/api/dashboards/db",
            data=json.dumps({"dashboard": dashboard, "overwrite": True}).encode(),
            headers={**admin_headers, "Content-Type": "application/json"},
        )
        assert import_status == 200, (import_status, import_body[:500])
        dashboard_status, dashboard_location, _ = _request(f"{base_url}{route}")
        assert dashboard_status == 200
        assert dashboard_location == ""


def _assert_viewer_can_explore_trace(base_url: str, trace_target: dict[str, Any]) -> None:
    explore_url = _explore_url(base_url, trace_target)
    status, location, body = _request(explore_url)

    assert status == 200, (status, location, body[:500])
    assert location == ""
    parsed_left = json.loads(
        urllib.parse.parse_qs(urllib.parse.urlsplit(explore_url).query)["left"][0]
    )
    assert parsed_left["datasource"] == trace_target["datasource"]["uid"]
    assert parsed_left["queries"][0]["datasource"] == trace_target["datasource"]
    assert parsed_left["queries"][0]["queryType"] == trace_target["queryType"]
    assert parsed_left["queries"][0]["query"] == TRACE_ID


def _assert_viewer_cannot_persist_dashboard(base_url: str) -> None:
    # viewers_can_edit grants Explore and temporary panel edits only.  It
    # must not accidentally grant permission to persist a dashboard.
    save_status, _, _ = _request(
        f"{base_url}/api/dashboards/db",
        data=b'{"dashboard":{"title":"must-not-save"},"overwrite":false}',
        headers={"Content-Type": "application/json"},
    )
    assert save_status == 403


def test_native_grafana_launcher_refuses_a_symlink_to_a_managed_home(tmp_path: Path) -> None:
    managed = tmp_path / "station" / "lgtm" / "native" / "grafana-home"
    managed.mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(managed, target_is_directory=True)

    with pytest.raises(ValueError, match="require a disposable homepath"):
        _start_grafana(tmp_path / "unused-binary", alias, {})


def test_shipped_grafana_runtime_contract() -> None:
    """Keep security and concurrency settings aligned between grafana.ini and runtime.env."""
    environment = _grafana_environment()
    ini = (NATIVE_DIR / "config/grafana.ini").read_text(encoding="utf-8")

    assert environment["GF_USERS_VIEWERS_CAN_EDIT"] == "true"
    assert "viewers_can_edit = true" in ini
    assert environment["GF_DATABASE_QUERY_RETRIES"] == "5"
    assert "query_retries = 5" in ini
    assert environment["GF_LIVE_MAX_CONNECTIONS"] == "0"
    assert "max_connections = 0" in ini


def test_default_dashboard_refresh_is_load_bounded() -> None:
    """The merged Meiva Ops dashboard (2026-08-23: the four dashboards collapsed
    into one) keeps the user-approved refresh: 10m; the default window is
    now-24h (user request 2026-09-14; it was now-6h under task #1399 to bound
    Loki query weight)."""
    for path in DASHBOARD_DIR.glob("meiva-*.json"):
        dashboard = json.loads(path.read_text(encoding="utf-8"))
        assert dashboard["refresh"] == "10m"
        assert dashboard["time"] == {"from": "now-24h", "to": "now"}


def test_shipped_alert_rules_provision_against_native_grafana(tmp_path: Path) -> None:
    """Grafana itself must accept every shipped alert expression on startup.

    YAML loading and structural tests cannot prove datasource query grammar or
    alert-expression wiring. CI runs this checksum-pinned native Grafana binary
    with the whole shipped provisioning tree and checks the provisioned API.
    """
    binary, home = _grafana_distribution()
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}/grafana"
    admin_user = "native-alert-contract-admin"
    admin_password = f"native-alert-contract-{TRACE_ID}"
    admin_headers = _basic_auth_headers(admin_user, admin_password)
    shutil.copytree(PROVISIONING_DIR, tmp_path / "provisioning")

    env = _native_grafana_env(
        port=port,
        base_url=base_url,
        tmp_path=tmp_path,
        admin_user=admin_user,
        admin_password=admin_password,
    )
    for directory in ("data", "logs", "plugins"):
        (tmp_path / directory).mkdir()

    process = _start_grafana(binary, home, env)
    try:
        _wait_until_healthy(base_url, process, _shipped_grafana_version())
        _assert_rules_provisioned(base_url, admin_headers)
        _assert_no_meiva_receiver(base_url, admin_headers)
    finally:
        _stop_grafana(process)


def test_a_station_provisioned_with_the_retired_webhook_loses_it_on_restart(
    tmp_path: Path,
) -> None:
    """A station's Grafana database keeps a file-provisioned contact point and policy tree after the
    file stops naming them; the shipped `contact.yml` resets the policy and deletes the receiver.

    The first start provisions the contact file a station ran before 2026-12-18; the second start
    reuses the same database with the shipped tree.
    """
    binary, home = _grafana_distribution()
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}/grafana"
    admin_user = "native-contact-migration-admin"
    admin_password = f"native-contact-migration-{TRACE_ID}"
    admin_headers = _basic_auth_headers(admin_user, admin_password)
    provisioning = tmp_path / "provisioning"
    shutil.copytree(PROVISIONING_DIR, provisioning)
    (provisioning / "alerting/contact.yml").write_text(RETIRED_CONTACT_YML, encoding="utf-8")
    env = _native_grafana_env(
        port=port,
        base_url=base_url,
        tmp_path=tmp_path,
        admin_user=admin_user,
        admin_password=admin_password,
    )
    for directory in ("data", "logs", "plugins"):
        (tmp_path / directory).mkdir()

    retired_env = {
        **env,
        "MEIVA_ALERTS_WEBHOOK_URL": "http://127.0.0.1:9/retired",
        "MEIVA_ALERTS_WEBHOOK_TOKEN": "retired",
    }
    process = _start_grafana(binary, home, retired_env)
    try:
        _wait_until_healthy(base_url, process, _shipped_grafana_version())
        assert "meiva-alerts-webhook" in _contact_point_uids(base_url, admin_headers)
        policy = _admin_get(base_url, "/api/v1/provisioning/policies", admin_headers)
        assert policy["receiver"] == "meiva-alerts-webhook"
    finally:
        _stop_grafana(process)

    shutil.copyfile(CONTACT_PATH, provisioning / "alerting/contact.yml")
    process = _start_grafana(binary, home, env)
    try:
        _wait_until_healthy(base_url, process, _shipped_grafana_version())
        _assert_rules_provisioned(base_url, admin_headers)
        _assert_no_meiva_receiver(base_url, admin_headers)
    finally:
        _stop_grafana(process)


def test_anonymous_viewer_can_open_tempo_trace_in_explore(tmp_path: Path) -> None:
    """Regression: a dashboard Trace link must not redirect Viewer to Home."""
    binary, home = _grafana_distribution()
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}/grafana"
    admin_user = "native-contract-admin"
    admin_password = f"native-contract-{TRACE_ID}"
    admin_headers = _basic_auth_headers(admin_user, admin_password)
    env = _native_grafana_env(
        port=port,
        base_url=base_url,
        tmp_path=tmp_path,
        admin_user=admin_user,
        admin_password=admin_password,
    )
    for directory in ("data", "logs", "plugins", "provisioning"):
        (tmp_path / directory).mkdir()

    process = _start_grafana(binary, home, env)
    try:
        _wait_until_healthy(base_url, process, _shipped_grafana_version())
        _assert_viewer_settings_and_retries(base_url, admin_headers)
        _import_shipped_dashboards_and_open_as_viewer(base_url, admin_headers)

        # No shipped dashboard links to Tempo since the 2026-08-23 merge
        # (the Recent traces panel left with meiva-overview; Tempo returns in a
        # later phase) — the Viewer-can-Explore contract is kept by building
        # the trace target a Tempo panel would carry.
        trace_target: dict[str, Any] = {
            "datasource": {"type": "tempo", "uid": "tempo"},
            "query": '{resource.service.name="meiva"}',
            "queryType": "traceql",
            "refId": "A",
        }
        _assert_viewer_can_explore_trace(base_url, trace_target)
        _assert_viewer_cannot_persist_dashboard(base_url)
    finally:
        _stop_grafana(process)
