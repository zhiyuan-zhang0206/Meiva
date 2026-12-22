"""Render external startup and run provider-backed recall inside MH."""

from collections.abc import Mapping

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.prompt.note_text import RuntimeSelection
from base.api_contracts.harness.arp.jsonl import PromptRequest, PromptResult, RecallPrompt
from base.api_contracts.machine_identity import MachineFacts
from base.clock import Clock
from base.lm.provider_keys import ProviderKeys
from meiva.support.context import MeivaContext
from meiva.support.context.identity import AgentIdentity
from meiva.support.credentials import NO_CREDENTIALS, read_credentials_file
from meiva_harness.input_composer.skill_context import external_skill_recall
from meiva_harness.input_composer.startup import ComposerSettings, external_startup
from meiva_harness.lm.providers.registry import build_model_catalog
from meiva_harness.runtime import build_slices, hosted_context


async def serve_prompt(
    request: PromptRequest, environment: Mapping[str, str], clock: Clock
) -> PromptResult:
    facts = request.facts
    settings = build_slices(facts.settings)
    catalog = build_model_catalog(home=facts.meiva_home)
    inputs = TimestampPolicy(facts.timestamps_enabled, facts.timezone, facts.now)
    if isinstance(request, RecallPrompt):
        credentials = NO_CREDENTIALS
        if request.credentials_file is not None and request.credentials_uid is not None:
            credentials = read_credentials_file(
                request.credentials_file, uid=request.credentials_uid
            )
        result = await external_skill_recall(
            request.text,
            request.source,
            history=request.history,
            prompted=set(request.prompted),
            agent_id=facts.agent,
            harness=facts.harness,
            settings=ComposerSettings(settings, catalog, ProviderKeys(credentials.delivered())),
            home=facts.meiva_home,
            environ=environment,
            now=facts.now,
            inputs=inputs,
        )
        return PromptResult(
            version=3,
            type="prompt_result",
            notes=() if result is None else (result.note.text,),
            identifiers=() if result is None else tuple(sorted(result.identifiers)),
        )
    hosted = None if facts.hosted_context is None else hosted_context(facts.hosted_context)
    context = (
        None
        if hosted is None
        else MeivaContext(
            agent=settings,
            catalog=catalog,
            clock_factory=lambda: clock,
            identity=AgentIdentity(facts.agent, owns_loop=True, workspace=facts.workspace),
            machine=MachineFacts.of(name=facts.node),
            meiva_home=facts.meiva_home,
            host_home=facts.host_home,
            user_home=facts.user_home,
            environ=environment,
            harness=facts.harness,
            hosted_context=hosted,
            extensions=hosted.extensions,
        )
    )
    notes = external_startup(
        agent=facts.agent,
        alias=facts.alias,
        label=facts.label,
        machine=facts.node,
        runtime=RuntimeSelection(facts.harness.value, facts.model, facts.effort),
        workspace=facts.workspace,
        home=facts.meiva_home,
        environ=environment,
        settings=ComposerSettings(settings, catalog, ProviderKeys({})),
        now=facts.now,
        inputs=inputs,
        context=context,
    )
    return PromptResult(
        version=3, type="prompt_result", notes=tuple(note.text for note in notes), identifiers=()
    )
