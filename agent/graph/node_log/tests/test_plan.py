import pytest

from agent.graph.node_log._plan import (
    StallConfig,
    StallProbe,
    stall_probe,
)


@pytest.mark.parametrize(
    ("node", "config", "probe"),
    [
        ("llm", StallConfig(0.0), None),
        ("llm", StallConfig(-1.0), None),
        ("claim", StallConfig(12.0), None),
        ("llm", StallConfig(12.0), StallProbe(task_dump_after_s=12.0, thread_dump_after_s=14.0)),
        ("exec", StallConfig(5.0), StallProbe(task_dump_after_s=5.0, thread_dump_after_s=7.0)),
        ("exec", StallConfig(5.0, 0.5), StallProbe(task_dump_after_s=5.0, thread_dump_after_s=5.5)),
    ],
)
def test_the_probe_arms_only_above_a_positive_threshold_and_never_for_an_idle_wait_node(
    node: str, config: StallConfig, probe: StallProbe | None
) -> None:
    assert stall_probe(node, config) == probe
