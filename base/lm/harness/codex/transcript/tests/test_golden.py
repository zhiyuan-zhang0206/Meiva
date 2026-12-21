from __future__ import annotations

import copy

from base.api_contracts.harness.arp.events import HarnessCause, TurnOrigin, Usage
from base.lm.harness.codex.transcript.rollout import (
    parse_rollout,
    parse_rollout_line,
)
from base.lm.harness.codex.transcript.tests.support import (
    CHILD_THREAD,
    LATE_COMMAND,
    arrival,
    as_list,
    as_obj,
    completed_items,
    kinds,
    load_lines,
    project,
    sent,
)
from base.lm.harness.session.transcript.drafts import (
    AnomalyKind,
    InboundPart,
    MatchBasis,
    SentInput,
    TimelineDraft,
)
from base.lm.harness.session.transcript.entries import (
    MAIN_RECORD,
    AgentText,
    Anomaly,
    AnyEntry,
    Compaction,
    HumanInput,
    Interrupt,
    Notice,
    Reasoning,
    TokenUsage,
    ToolCall,
    ToolResult,
    ToolStatus,
    TurnEnd,
)

TURN_S1_A = "00000000-0000-7000-8000-000000000029"
TURN_S1_B = "00000000-0000-7000-8000-000000000042"
TURN_S2 = "00000000-0000-7000-8000-000000000049"
TURN_S3_A = "00000000-0000-7000-8000-000000000067"
TURN_S3_B = "00000000-0000-7000-8000-000000000071"
TURN_COMPACT = "00000000-0000-7000-8000-000000000120"
PARENT_TURN = "00000000-0000-7000-8000-000000000088"


def _of[T](entries: list[AnyEntry], kind: type[T]) -> list[T]:
    return [entry for entry in entries if isinstance(entry, kind)]


def _sorted_by_key(drafts: list[TimelineDraft]) -> list[TimelineDraft]:
    return sorted(drafts, key=lambda draft: draft.key)


def test_a_plain_turn_reads_reasoning_a_command_and_the_answer() -> None:
    entries = parse_rollout(load_lines("basic/rollout.jsonl"), record=MAIN_RECORD)
    _, projection = project(entries, sent("cid-s1-a", "first"), sent("cid-s1-b", "second"))
    first = [draft for draft in arrival(projection) if draft.turn == TURN_S1_A]
    assert [draft.kind.value for draft in first] == [
        "user_message",
        "assistant_message",
        "tool_call",
        "tool_call_output",
        "assistant_message",
    ]
    call, output = first[2], first[3]
    assert call.tool_name == "command"
    assert call.tool_input == {
        "command": "/bin/zsh -lc 'echo hello-cx'",
        "cwd": "/work",
    }
    assert call.tool_use_id == output.tool_use_id == "exec-00000000-0000-7000-8000-000000000037"
    assert output.payload == "hello-cx\n"
    assert output.tool_status is ToolStatus.OK
    assert output.exec_ms == 0
    assert first[1].payload.startswith("\u6211\u5148\u8ba1\u7b97")
    # meiva:note
    # Reasoning is encrypted: the entry says it happened, the timeline shows nothing for it.
    assert [entry.text for entry in _of(entries, Reasoning)] == ["", "", ""]
    assert not any(draft.kind.value == "reasoning" for draft in projection.drafts)


def test_a_recorded_thread_has_stable_draft_keys_payloads_and_turn_ends() -> None:
    entries = parse_rollout(load_lines("basic/rollout.jsonl"), record=MAIN_RECORD)
    _, projection = project(entries, sent("cid-s1-a", "first"), sent("cid-s1-b", "second"))
    assert [(draft.key, draft.payload) for draft in arrival(projection)] == [
        ("user:00000000-0000-7000-8000-000000000031#inbound-cid-basic-1", "first"),
        (
            "agent:msg_030b903b4ac40dc37fd7b179c90a0b844c7a31bc203a7a62c5",
            "\u6211\u5148\u8ba1\u7b97\u4e58\u79ef\uff0c\u7136\u540e\u6267\u884c\u6307\u5b9a\u547d\u4ee4\u3002",
        ),
        ("call:exec-00000000-0000-7000-8000-000000000037", ""),
        ("result:exec-00000000-0000-7000-8000-000000000037", "sample-one\n"),
        (
            "agent:msg_174fc23d45cad7271bc6c98d80c08c2d4ee4bf98ebaf4cbe70",
            "17 \u00d7 23 = 391\n\n\u547d\u4ee4\u8f93\u51fa\uff1a`hello-cx`",
        ),
        ("user:00000000-0000-7000-8000-000000000044#inbound-cid-basic-2", "second"),
        ("agent:msg_5fc3295b85ee1609011c3ade3a7e542e0d87e07271fd1fc819", "Red"),
    ]
    assert [(closed.turn, closed.reason) for closed in projection.turns_closed] == [
        (TURN_S1_A, "completed"),
        (TURN_S1_B, "completed"),
    ]


def test_the_rollout_supplies_usage_per_sample_and_per_turn() -> None:
    rollout = parse_rollout(load_lines("basic/rollout.jsonl"), record=MAIN_RECORD)
    projector, _ = project(rollout)
    samples = _of(rollout, TokenUsage)
    assert len(samples) == 3
    assert all(sample.message_ref.startswith("resp_") for sample in samples)
    by_turn = projector.usage_by_turn()
    assert by_turn[TURN_S1_A].usage == Usage(
        input_tokens=30284, output_tokens=207, cache_read_input_tokens=26368
    )
    assert by_turn[TURN_S1_A].messages == 2
    assert by_turn[TURN_S1_B].usage == Usage(
        input_tokens=20461, output_tokens=28, cache_read_input_tokens=11520
    )
    assert by_turn[TURN_S1_B].reliable


def test_b_a_text_image_text_input_expands_into_the_messages_it_carried() -> None:
    entries = parse_rollout(load_lines("basic/rollout.jsonl"), record=MAIN_RECORD)
    (input_b,) = [entry for entry in _of(entries, HumanInput) if entry.wire_id == "cid-s1-b"]
    assert (
        input_b.text
        == "Part one: the picture below is a solid color.\nPart two: name that color in one word."
    )
    combined = SentInput(
        key="input-b",
        wire_id="cid-s1-b",
        text=input_b.text,
        parts=(
            InboundPart("msg-1", "Part one: the picture below is a solid color.", ("img-1",)),
            InboundPart("msg-2", "Part two: name that color in one word."),
        ),
    )
    _, projection = project(entries, sent("cid-s1-a", "first"), combined)
    shown = [
        draft
        for draft in arrival(projection)
        if draft.kind.value == "user_message" and draft.turn == TURN_S1_B
    ]
    assert [(draft.part_ref, draft.slot, draft.images) for draft in shown] == [
        ("msg-1", 0, ("img-1",)),
        ("msg-2", 1, ()),
    ]
    assert shown[0].key == f"{input_b.key}#msg-1"
    delivery = projection.deliveries[-1]
    assert (delivery.input_key, delivery.basis, delivery.turn) == (
        "input-b",
        MatchBasis.WIRE_ID,
        TURN_S1_B,
    )
    assert not delivery.joined_running_turn


def test_c_a_steer_joins_the_turn_it_was_sent_into() -> None:
    inputs = (sent("cid-s2-a", "run"), sent("cid-s2-steer", "also"))
    entries = parse_rollout(load_lines("steer/rollout.jsonl"), record=MAIN_RECORD)
    _, projection = project(entries, *inputs)
    first, steer = projection.deliveries
    assert (first.input_key, first.joined_running_turn) == ("input-cid-s2-a", False)
    assert (steer.input_key, steer.joined_running_turn) == ("input-cid-s2-steer", True)
    assert first.turn == steer.turn == TURN_S2
    assert projection.unmatched_inputs == ()
    assert [(o.turn, o.origin) for o in projection.turns_observed] == [(TURN_S2, TurnOrigin.INPUT)]
    assert kinds(projection) == [
        "user_message",
        "user_message",
        "tool_call",
        "tool_call_output",
        "assistant_message",
    ]


def test_d_an_interrupt_closes_its_turn_and_the_lost_steer_never_appears() -> None:
    entries = parse_rollout(load_lines("interrupt/rollout.jsonl"), record=MAIN_RECORD)
    assert [entry.turn for entry in _of(entries, Interrupt)] == [TURN_S3_A, TURN_S3_B]
    lost_steer = sent("cid-s3-steer", "also say STEERED")
    _, projection = project(entries, sent("cid-s3-a", "run"), sent("cid-s3-b", "write"), lost_steer)
    assert [(closed.turn, closed.reason) for closed in projection.turns_closed] == [
        (TURN_S3_A, "interrupted"),
        (TURN_S3_B, "interrupted"),
    ]
    markers = [draft for draft in projection.drafts if draft.kind.value == "system_note"]
    assert [(draft.payload, draft.turn) for draft in markers] == [
        ("status:Turn interrupted", TURN_S3_A),
        ("status:Turn interrupted", TURN_S3_B),
    ]
    assert {delivery.input_key for delivery in projection.deliveries} == {
        "input-cid-s3-a",
        "input-cid-s3-b",
    }
    assert not any("STEERED" in draft.payload for draft in projection.drafts)
    # meiva:note
    # The streamed half answer of the second turn was never recorded, so that turn shows no agent text.
    assert [draft.kind.value for draft in arrival(projection) if draft.turn == TURN_S3_B] == [
        "user_message",
        "system_note",
    ]


def _late_command_arrivals() -> tuple[list[AnyEntry], list[AnyEntry], list[AnyEntry]]:
    entries = parse_rollout(load_lines("interrupt/rollout.jsonl"), record=MAIN_RECORD)
    late = [
        entry
        for entry in entries
        if isinstance(entry, ToolCall | ToolResult) and entry.call_id == LATE_COMMAND
    ]
    others = [entry for entry in entries if entry not in late]
    next_turn = [entry for entry in others if entry.turn == TURN_S3_B]
    first_turn = [entry for entry in others if entry.turn == TURN_S3_A]
    after_next_turn = first_turn + next_turn + late
    result_before_call = first_turn + next_turn + late[::-1]
    return first_turn + late + next_turn, after_next_turn, result_before_call


def test_e_a_command_that_finished_late_is_appended_when_it_arrives_with_its_own_turn() -> None:
    entries, after_next_turn, result_before_call = _late_command_arrivals()
    inputs = (sent("cid-s3-a", "run"), sent("cid-s3-b", "write"))
    _, natural = project(entries, *inputs)
    _, late = project(after_next_turn, *inputs)
    _, reversed_result = project(result_before_call, *inputs)
    emitted = arrival(late)
    position = {draft.key: index for index, draft in enumerate(emitted)}
    next_user = next(draft for draft in emitted if draft.turn == TURN_S3_B)
    call = emitted[position[f"call:{LATE_COMMAND}"]]
    output = emitted[position[f"result:{LATE_COMMAND}"]]
    assert call.turn == output.turn == TURN_S3_A
    assert position[next_user.key] < position[call.key] < position[output.key]
    assert output.exec_ms == 29889
    assert _sorted_by_key(list(natural.drafts)) == _sorted_by_key(list(late.drafts))
    assert _sorted_by_key(list(natural.drafts)) == _sorted_by_key(list(reversed_result.drafts))


def test_e_a_background_command_that_outlived_its_turn_is_appended_after_the_reply() -> None:
    rows = load_lines("late_command/rollout.jsonl")
    entries = parse_rollout(rows, record=MAIN_RECORD)
    assert isinstance(entries[-3], TurnEnd)
    call, result = entries[-2:]
    assert isinstance(call, ToolCall) and isinstance(result, ToolResult)
    assert call.call_id == result.call_id == "exec-00000000-0000-7000-8000-000000000086"
    _, projection = project(entries, sent("cid-s4-a", "start"))
    assert kinds(projection) == [
        "user_message",
        "assistant_message",
        "tool_call",
        "tool_call_output",
    ]
    assert {draft.turn for draft in projection.drafts} == {"00000000-0000-7000-8000-000000000076"}


def test_f_the_two_writes_of_one_message_are_read_once() -> None:
    rollout = parse_rollout(load_lines("steer/rollout.jsonl"), record=MAIN_RECORD)
    answer = "agent:msg_7bbe4ed381ce5962f11f729f03a2f1bcea4216ff628c8dbee7"
    assert [entry.key for entry in _of(rollout, AgentText)].count(answer) == 1
    reasoning_keys = [entry.key for entry in _of(rollout, Reasoning)]
    assert len(reasoning_keys) == 2 and len(set(reasoning_keys)) == 2
    _, projection = project(rollout, sent("cid-s2-a", "run"), sent("cid-s2-steer", "also"))
    assert [draft.key for draft in projection.drafts].count(answer) == 1
    assert (
        len([draft for draft in projection.drafts if draft.kind.value == "assistant_message"]) == 1
    )


def test_g_the_sub_agent_report_is_a_notice_and_its_spend_stays_apart() -> None:
    rollout = parse_rollout(load_lines("subagent/rollout.jsonl"), record=MAIN_RECORD)
    (notice,) = _of(rollout, Notice)
    assert notice.cause is HarnessCause.BACKGROUND_TASK
    assert notice.text == (
        '{"agent_path":"00000000-0000-7000-8000-000000000111","status":{"completed":"Goodbye"}}'
    )
    # meiva:note
    # The child's own rollout was not recorded. A sample of the parent's file read as the child's
    # (with its own response id) stands in for it, to show the record keeps the two tallies apart.
    sample = next(
        line
        for line in load_lines("subagent/rollout.jsonl")
        if line["type"] == "token_usage_record"
    )
    child_sample = copy.deepcopy(sample)
    as_obj(child_sample["payload"])["response_id"] = "resp_child_1"
    child_usage = parse_rollout_line(child_sample, record=CHILD_THREAD)
    projector, projection = project(rollout + child_usage)
    assert projector.usage_by_record()[MAIN_RECORD].messages == 5
    assert projector.usage_by_record()[CHILD_THREAD].messages == 1
    assert projector.usage_by_turn()[PARENT_TURN].messages == 5
    notices = [draft for draft in projection.drafts if draft.kind.value == "system_note"]
    assert [draft.source for draft in notices] == ["background_task"]
    assert not [
        observed for observed in projection.turns_observed if observed.origin is TurnOrigin.HARNESS
    ]


def test_recorded_spawn_owns_its_completion_notice() -> None:
    entries = parse_rollout(load_lines("rollout/spawn.jsonl"), record=MAIN_RECORD)
    (call,) = [entry for entry in _of(entries, ToolCall) if entry.name == "spawnAgent"]
    (notice,) = _of(entries, Notice)
    assert notice.call_id == call.call_id == "exec-00000000-0000-7000-8000-000000000234"


def test_completion_identity_comes_from_the_parent_record_and_human_text_stays_an_input() -> None:
    rows = load_lines("subagent/rollout.jsonl")
    notice_id = "msg_00000000-0000-7000-8000-000000000116"
    genuine = next(row for row in rows if as_obj(row["payload"]).get("id") == notice_id)
    ordinal = genuine["ordinal"]
    assert isinstance(ordinal, int)

    sender = "second-child"
    other = copy.deepcopy(genuine)
    other["ordinal"] = ordinal + 1
    other_payload = as_obj(other["payload"])
    other_payload["id"] = "second-notice"
    other_content = as_obj(as_list(other_payload["content"])[0])
    other_content["text"] = str(other_content["text"]).replace(CHILD_THREAD, sender)

    human_echo = copy.deepcopy(genuine)
    human_echo["ordinal"] = ordinal + 2
    human_payload = as_obj(human_echo["payload"])
    human_payload["id"] = "human-echo"
    human_payload["internal_chat_message_metadata_passthrough"] = {
        "content_item_kinds": ["user.text"],
        "content_item_metadata": [{"provenance": {"type": "user"}}],
    }
    human_text = str(as_obj(as_list(human_payload["content"])[0])["text"])
    human_input = {
        "timestamp": genuine["timestamp"],
        "ordinal": ordinal + 3,
        "type": "event_msg",
        "payload": {
            "type": "item_completed",
            "turn_id": PARENT_TURN,
            "started_at_ms": 1767225600000,
            "item": {
                "type": "UserMessage",
                "id": "human-input",
                "client_id": "human-echo",
                "content": [{"type": "text", "text": human_text}],
            },
        },
    }
    entries = parse_rollout([genuine, other, human_echo, human_input, genuine], record=MAIN_RECORD)
    _, projection = project(entries, sent("human-echo", human_text))
    markers = [draft for draft in projection.drafts if draft.kind.value == "system_note"]
    assert [draft.key for draft in markers] == [f"notice:{notice_id}", "notice:second-notice"]
    assert markers[0].payload == markers[1].payload.replace(sender, CHILD_THREAD)
    [shown_input] = [draft for draft in projection.drafts if draft.kind.value == "user_message"]
    assert shown_input.payload == human_text


def test_h_a_compaction_is_a_marker_in_its_own_turn_with_its_own_spend() -> None:
    entries = parse_rollout(load_lines("rollout/compaction.jsonl"), record=MAIN_RECORD)
    (compaction,) = _of(entries, Compaction)
    assert compaction.turn == TURN_COMPACT
    projector, projection = project(entries, sent("cid-s7-a", "resume"))
    markers = [draft for draft in projection.drafts if draft.kind.value == "system_note"]
    assert [(draft.payload, draft.turn) for draft in markers] == [
        ("status:Context compacted", TURN_COMPACT)
    ]
    assert {
        turn: spend.usage.output_tokens for turn, spend in projector.usage_by_turn().items()
    } == {
        "00000000-0000-7000-8000-000000000117": 11,
        TURN_COMPACT: 308,
    }
    assert [closed.reason for closed in projection.turns_closed if closed.turn == TURN_COMPACT] == [
        "completed"
    ]


def test_i_an_unknown_item_type_is_skipped_and_reported_once_per_type() -> None:
    rows = load_lines("basic/rollout.jsonl")
    reasoning = completed_items(rows, "Reasoning")
    as_obj(reasoning[0]["item"])["type"] = "HolographicNote"
    as_obj(reasoning[1]["item"])["type"] = "HolographicNote"
    as_obj(reasoning[2]["item"])["type"] = "Plan"
    entries = parse_rollout(rows, record=MAIN_RECORD)
    assert [entry.detail for entry in _of(entries, Anomaly)] == [
        "item_completed/HolographicNote",
        "item_completed/HolographicNote",
        "item_completed/Plan",
    ]
    projector, projection = project(entries, sent("cid-s1-a", "first"), sent("cid-s1-b", "second"))
    assert sorted((a.anomaly, a.detail) for a in projection.anomalies) == [
        (AnomalyKind.UNKNOWN_TYPE, "item_completed/HolographicNote"),
        (AnomalyKind.UNKNOWN_TYPE, "item_completed/Plan"),
    ]
    assert not any("HolographicNote" in draft.payload for draft in projection.drafts)
    again = projector.feed(entries)
    assert again.anomalies == () and again.drafts == ()
    _, fresh = project(parse_rollout(rows, record=MAIN_RECORD))
    assert len(fresh.anomalies) == 2


def test_i_a_known_type_without_a_field_it_needs_is_a_missing_field() -> None:
    rows = load_lines("basic/rollout.jsonl")
    first_reply, _, second_turn_reply = completed_items(rows, "AgentMessage")
    (command,) = completed_items(rows, "CommandExecution")
    [part] = as_list(as_obj(first_reply["item"])["content"])
    del as_obj(part)["text"]
    as_obj(command["item"])["status"] = "teleported"
    del second_turn_reply["turn_id"]
    entries = parse_rollout(rows, record=MAIN_RECORD)
    found = {(entry.anomaly, entry.detail) for entry in _of(entries, Anomaly)}
    assert found == {
        (AnomalyKind.MISSING_FIELD, "text"),
        (AnomalyKind.UNKNOWN_TYPE, "commandExecution.status=teleported"),
        (AnomalyKind.MISSING_FIELD, "turn_id"),
    }
    _, projection = project(entries, sent("cid-s1-a", "first"), sent("cid-s1-b", "second"))
    assert len(projection.anomalies) == 3
    assert [draft.kind.value for draft in arrival(projection)] == [
        "user_message",
        "assistant_message",
        "user_message",
    ]


def test_a_command_adds_its_call_and_result_when_the_completion_row_arrives() -> None:
    *prefix, completed = load_lines("late_command/rollout.jsonl")
    entries = parse_rollout(prefix, record=MAIN_RECORD)
    assert not _of(entries, ToolCall) and not _of(entries, ToolResult)
    projector, first = project(entries, sent("cid-s4-a", "start"))
    assert kinds(first) == ["user_message", "assistant_message"]
    second = projector.feed(parse_rollout_line(completed, record=MAIN_RECORD))
    assert [(draft.kind.value, draft.payload) for draft in second.drafts] == [
        ("tool_call", ""),
        ("tool_call_output", "BGLATE\n"),
    ]
    call, output = second.drafts
    assert call.tool_use_id == output.tool_use_id == "exec-00000000-0000-7000-8000-000000000086"
    assert output.tool_status is ToolStatus.OK and output.exec_ms == 13890


def test_a_tool_result_completes_a_call_already_projected() -> None:
    completed = load_lines("late_command/rollout.jsonl")[-1]
    call_only = copy.deepcopy(completed)
    # meiva:note
    # The CLI writes completed commands. A modified row exercises projection across
    # separate call and result arrivals using the same command ID.
    as_obj(as_obj(call_only["payload"])["item"])["status"] = "inProgress"
    (call,) = parse_rollout_line(call_only, record=MAIN_RECORD)
    assert isinstance(call, ToolCall)
    projector, first = project([call])
    assert kinds(first) == ["tool_call"]
    second = projector.feed(parse_rollout_line(completed, record=MAIN_RECORD))
    (output,) = second.drafts
    assert (output.kind.value, output.payload, output.exec_ms) == (
        "tool_call_output",
        "BGLATE\n",
        13890,
    )
    assert output.tool_use_id == call.call_id


def test_j_feeding_the_same_entries_twice_projects_nothing_the_second_time() -> None:
    rows = load_lines("steer/rollout.jsonl")
    entries = parse_rollout(rows, record=MAIN_RECORD)
    projector, first = project(entries, sent("cid-s2-a", "run"), sent("cid-s2-steer", "also"))
    assert first.drafts and len(first.deliveries) == 2
    second = projector.feed(entries)
    assert second.drafts == () and second.deliveries == ()
    assert second.turns_observed == () and second.turns_closed == ()
    assert parse_rollout(rows, record=MAIN_RECORD) == entries


def test_a_rollout_window_that_starts_mid_turn_uses_the_turns_already_seen() -> None:
    rows = load_lines("steer/rollout.jsonl")
    tail = rows[next(i for i, row in enumerate(rows) if row["ordinal"] == 18) :]
    cold = _of(parse_rollout(tail, record=MAIN_RECORD), HumanInput)
    warm = _of(parse_rollout(tail, record=MAIN_RECORD, input_turns={TURN_S2}), HumanInput)
    assert [(entry.wire_id, entry.joined_running_turn) for entry in cold] == [
        ("cid-s2-steer", False)
    ]
    assert [(entry.wire_id, entry.joined_running_turn) for entry in warm] == [
        ("cid-s2-steer", True)
    ]
    whole = _of(parse_rollout(rows, record=MAIN_RECORD), HumanInput)
    assert [entry.joined_running_turn for entry in whole] == [False, True]


def test_a_reply_names_the_item_the_stream_names_it_by() -> None:
    rollout = parse_rollout(load_lines("steer/rollout.jsonl"), record=MAIN_RECORD)
    replies = _of(rollout, AgentText)
    assert replies
    assert [entry.block for entry in replies] == [
        entry.key.removeprefix("agent:") for entry in replies
    ]
