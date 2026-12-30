from datetime import UTC, datetime

from base.lm.harness.antigravity.trajectory import (
    RunStatus,
    parse_trajectory,
    parse_trajectory_steps,
)
from base.lm.harness.antigravity.trajectory_fields import summary_activity


def test_native_timer_fields_in_both_step_endpoints() -> None:
    # agy 1.6.5, timer-r2/armed. Strip fields unrelated to task identity.
    step = {
        "type": "CORTEX_STEP_TYPE_GENERIC",
        "status": "CORTEX_STEP_STATUS_RUNNING",
        "taskDetails": {
            "id": "parent/task-2",
            "title": "8s timer",
            "description": "Timer: 8s, Prompt: wake",
            "movedToBackgroundAt": "2026-12-30T05:59:00.303076Z",
        },
        "metadata": {
            "toolCall": {"id": "call-1", "name": "schedule", "argumentsJson": "{}"},
        },
        "generic": {
            "result": {
                "payload": {
                    "@type": "type.googleapis.com/exa.cortex.core.tools.Schedule",
                    "mode": "timer",
                    "fireTime": "2026-12-30T05:59:08.301881Z",
                }
            }
        },
    }
    result = parse_trajectory(
        {
            "status": "CASCADE_RUN_STATUS_IDLE",
            "trajectory": {"steps": [step]},
            "numTotalSteps": 1,
        }
    )
    assert result.steps == parse_trajectory_steps({"steps": [step]})
    (timer,) = result.steps
    assert timer.task is not None and timer.task.id == "parent/task-2"
    assert timer.task.title == "8s timer"
    assert timer.task.description == "Timer: 8s, Prompt: wake"
    assert (
        timer.task.moved_to_background_at
        == datetime(2026, 12, 30, 5, 59, 0, 303076, tzinfo=UTC).timestamp()
    )
    assert timer.tool_call is not None and timer.tool_call.id == "call-1"
    assert timer.tool_call.name == "schedule" and timer.tool_call.arguments_json == "{}"
    assert timer.schedule is not None and timer.schedule.mode == "timer"
    assert (
        timer.schedule.fire_time == datetime(2026, 12, 30, 5, 59, 8, 301881, tzinfo=UTC).timestamp()
    )


def test_native_cancel_command_subagent_and_callback_fields() -> None:
    raw = {
        "status": "CASCADE_RUN_STATUS_CANCELING",
        "numTotalSteps": 5,
        "trajectory": {
            "steps": [
                {"generic": {"args": {"CommandLine": "sleep 15"}}},
                {
                    "status": "CORTEX_STEP_STATUS_CANCELED",
                    "runCommand": {"commandLine": "sleep 15", "exitCode": -1},
                },
                {"invokeSubagent": {"results": [{"conversationId": "child"}]}},
                {
                    "systemMessage": {
                        "agentMessage": {
                            "sender": "child",
                            "sourceMetadata": {"tool": {"conversationId": "child", "stepIndex": 2}},
                        }
                    }
                },
                {
                    "generic": {
                        "result": {
                            "payload": {
                                "@type": "type.googleapis.com/exa.cortex.core.tools.Schedule",
                                "mode": "timer",
                                "outcome": "fired",
                            }
                        }
                    }
                },
            ]
        },
    }
    trajectory = parse_trajectory(raw)
    assert trajectory.status is RunStatus.CANCELING and trajectory.is_live()
    running, canceled, invoke, notice, fired = trajectory.steps
    assert running.command_line == "sleep 15" and running.exit_code is None
    assert canceled.command_line == "sleep 15" and canceled.exit_code == -1
    assert invoke.subagent_ids == ("child",)
    assert notice.agent_message is not None and notice.agent_message.sender == "child"
    assert notice.agent_message.source_metadata == {
        "tool": {"conversationId": "child", "stepIndex": 2},
    }
    assert fired.schedule is not None and fired.schedule.outcome == "fired"
    assert fired.schedule.fire_time is None


def test_native_summary_with_omitted_zero_values() -> None:
    activity = summary_activity(
        {
            "backgroundTaskCount": 2,
            "hasRunningSubagents": True,
            "notFullyIdle": True,
        }
    )
    assert activity.background_task_count == 2
    assert activity.has_running_subagents and activity.not_fully_idle
    idle = summary_activity({"status": "CASCADE_RUN_STATUS_IDLE"})
    assert idle.background_task_count == 0
    assert not idle.has_running_subagents and not idle.not_fully_idle
