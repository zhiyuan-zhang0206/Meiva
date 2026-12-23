# Base Library Entry Points

## Entry points

- `meiva_harness/lm/factory.py:build_chat_model` — dispatches to the appropriate LangChain chat model based on model name prefix
- `meiva_harness/lm/factory.py:validate_model_launch` — model, explicit effort and provider-key checks at the spawn boundary (`validate_model_config` is the config-only part)
- `base/lm/pricing/__init__.py:cost_usd` — three-tier cost calculation
- `base/api_contracts/agent_contract.py:AgentStatus` — agent lifecycle status enum (RUNNING / IDLING)
- `meiva_harness/messages/kwargs.py:read_meiva_kwargs` — typed reading entry point for message `additional_kwargs`


Parent: [Base Library](base.md).
