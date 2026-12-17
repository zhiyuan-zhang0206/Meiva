import hashlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from base.telemetry.metrics.core import catalog
from base.telemetry.metrics.grafana_dashboard import render_dashboard, render_to_json
from cli.commands.observability.dashboard_specs import feature_metric_specs

specs = feature_metric_specs()
core = catalog.collect_core_metrics()
digest = hashlib.sha256(render_to_json(render_dashboard(core, specs)).encode()).hexdigest()
sys.stdout.write(digest + "\n")
