# meiva:note
# Skill recall must handle colon-delimited, dotted, and >64-character skill identifiers cleanly
# both on the default Liquid SystemOne provider (verbatim keys) and on Gemini (wire-key translation).
# meiva:link meiva_harness/agent/graph/docs/skill-recall.md
from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import UTC, datetime

import httpx

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.prompt.capabilities import recall_candidates
from base.agents.prompt.skill_selection import SkillView
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.env.tests.configuration import defaults, fixture_slices
from base.lm.decision_types import DecisionBinding, DecisionBuildContext
from base.log.tests.log_records import LogRecords
from base.packages.skills.tree import Skill
from meiva.support.context.tests.agents import agent_uuid
from meiva_harness.agent.messages import InboundTimes, inbound_message
from meiva_harness.input_composer.recall.skill_recall import recall_skills
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.tests.packages.model_catalog import inert_keys

_GEMINI_QUESTION_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_LONG_LEAF = "reproducible-measurement-and-ablation-control-playbook"
_LONG_IDENTIFIER = f"meiva-serious-research:practices:{_LONG_LEAF}"


def _sample_skills() -> tuple[Skill, ...]:
    return (
        Skill(
            name="mcp",
            description="Add, inspect, or remove MCP servers.",
            path="/skills/meiva-guide/mcp/SKILL.md",
            namespace=("meiva-guide",),
        ),
        Skill(
            name="rss",
            description="Fetch RSS and Atom feeds.",
            path="/skills/rss-pack/rss/SKILL.md",
            namespace=("rss-pack",),
        ),
        Skill(
            name=_LONG_LEAF,
            description="Design reproducible ablation measurements.",
            path=f"/skills/meiva-serious-research/practices/{_LONG_LEAF}/SKILL.md",
            namespace=("meiva-serious-research", "practices"),
        ),
    )


async def test_liquid_provider_recalls_colon_and_over_64_char_subskills(
    model_catalog: ModelCatalog,
    loguru_records: LogRecords,
) -> None:
    candidates = recall_candidates(
        SkillView(inject=("*",), expand=(), disabled=(), skills=_sample_skills())
    )
    assert len(_LONG_IDENTIFIER) > 64

    provider = model_catalog.decisions.provider_of("liquid-d1.2-ultra")
    assert provider is not None
    original_build = provider.build
    wire_keys_seen: list[list[str]] = []

    def liquid_decisions(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.liquid.ai/decisions/v1/systemone"
        body = object_of(json.loads, request.content)
        assert is_object_dict(body)
        assert body.get("model") == "d1.2-ultra"
        questions = body.get("questions")
        assert is_object_dict(questions) and questions
        wire_keys_seen.append(list(questions))
        answers: dict[str, dict[str, object]] = {}
        for qid in questions:
            relevant = qid in {"meiva-guide:mcp", _LONG_IDENTIFIER}
            answers[qid] = {"type": "noul", "noul": 0.92 if relevant else 0.04}
        return httpx.Response(
            200,
            json={
                "model": "d1.2-ultra",
                "answers": answers,
                "usage": {"input_tokens": 175, "output_tokens": 0},
            },
        )

    def build(ctx: DecisionBuildContext) -> DecisionBinding:
        return original_build(replace(ctx, transport=httpx.MockTransport(liquid_decisions)))

    catalog = replace(
        model_catalog,
        decisions=replace(
            model_catalog.decisions,
            providers={
                **model_catalog.decisions.providers,
                provider.prefix: replace(provider, build=build),
            },
        ),
    )

    result = await recall_skills(
        [
            inbound_message(
                content="Add an MCP server and check the ablation measurement rubric.",
                source="user",
                inbound_id=1,
                body_start=0,
                times=InboundTimes(
                    arrived_at=None, picked_up_at=datetime(2026, 11, 29, tzinfo=UTC)
                ),
            )
        ],
        candidates,
        agent=fixture_slices(
            {"skill_recall_model": "liquid-d1.2-ultra"}, default_reader=defaults()
        ),
        catalog=catalog,
        keys=inert_keys(catalog),
        agent_id=agent_uuid(7683),
        created_at=datetime(2026, 11, 29, tzinfo=UTC),
        inputs=TimestampPolicy.off(),
    )

    assert wire_keys_seen == [["meiva-guide:mcp", "rss-pack:rss", _LONG_IDENTIFIER]]
    assert loguru_records.messages("WARNING") == []
    assert result is not None
    assert result.identifiers == {"meiva-guide:mcp", _LONG_IDENTIFIER}
    usage_rows = loguru_records.extras(event="llm_usage")
    assert len(usage_rows) == 1
    assert usage_rows[0]["model"] == "liquid-d1.2-ultra"
    assert usage_rows[0]["in_total"] == 175


async def test_gemini_provider_recalls_colon_and_over_64_char_subskills_without_http_400(
    model_catalog: ModelCatalog,
    loguru_records: LogRecords,
) -> None:
    candidates = recall_candidates(
        SkillView(inject=("*",), expand=(), disabled=(), skills=_sample_skills())
    )
    assert len(_LONG_IDENTIFIER) > 64

    provider = model_catalog.decisions.provider_of("gemini-decision-2")
    assert provider is not None
    original_build = provider.build
    wire_keys_seen: list[list[str]] = []

    def strict_gemini_decisions(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://generativelanguage.googleapis.com/v1beta/decisions"
        body = object_of(json.loads, request.content)
        assert is_object_dict(body)
        assert body.get("model") == "gemini-decision-2"
        questions = body.get("questions")
        assert is_object_dict(questions) and questions
        for qid in questions:
            if not _GEMINI_QUESTION_ID.fullmatch(qid):
                return httpx.Response(
                    400,
                    json={
                        "error": {
                            "code": 400,
                            "message": (
                                f"* CreateDecisionRequest.questions[{qid}]: "
                                "question IDs must be 1-64 characters matching [A-Za-z0-9_-]+"
                            ),
                            "status": "INVALID_ARGUMENT",
                        }
                    },
                )
        keys = list(questions)
        wire_keys_seen.append(keys)
        answers: dict[str, dict[str, object]] = {}
        for qid, payload in questions.items():
            assert is_object_dict(payload)
            instructions = payload.get("instructions")
            assert isinstance(instructions, str)
            relevant = "meiva-guide:mcp" in instructions or _LONG_IDENTIFIER in instructions
            prob = 0.92 if relevant else 0.04
            answers[qid] = {
                "type": "noul",
                "noul": prob,
                "confidence": max(prob, 1.0 - prob),
            }
        return httpx.Response(
            200,
            json={
                "model": "gemini-decision-2",
                "answers": answers,
                "usage": {"total_input_tokens": 175, "total_output_tokens": 0},
            },
        )

    def build(ctx: DecisionBuildContext) -> DecisionBinding:
        return original_build(replace(ctx, transport=httpx.MockTransport(strict_gemini_decisions)))

    catalog = replace(
        model_catalog,
        decisions=replace(
            model_catalog.decisions,
            providers={
                **model_catalog.decisions.providers,
                provider.prefix: replace(provider, build=build),
            },
        ),
    )

    result = await recall_skills(
        [
            inbound_message(
                content="Add an MCP server and check the ablation measurement rubric.",
                source="user",
                inbound_id=1,
                body_start=0,
                times=InboundTimes(
                    arrived_at=None, picked_up_at=datetime(2026, 11, 16, tzinfo=UTC)
                ),
            )
        ],
        candidates,
        agent=fixture_slices({}, default_reader=defaults()),
        catalog=catalog,
        keys=inert_keys(catalog),
        agent_id=agent_uuid(7683),
        created_at=datetime(2026, 11, 16, tzinfo=UTC),
        inputs=TimestampPolicy.off(),
    )

    assert wire_keys_seen == [["q0", "q1", "q2"]]
    assert loguru_records.messages("WARNING") == []
    assert result is not None
    assert result.identifiers == {"meiva-guide:mcp", _LONG_IDENTIFIER}
    usage_rows = loguru_records.extras(event="llm_usage")
    assert len(usage_rows) == 1
    assert usage_rows[0]["model"] == "gemini-decision-2"
    assert usage_rows[0]["in_total"] == 175
