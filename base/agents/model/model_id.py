# meiva:link meiva_meta_harness/docs/agents/harness/harness-models.md
def normalize_model_id(model_id: str) -> str:
    cleaned = model_id.strip()
    return cleaned[:-4] if cleaned.lower().endswith("[1m]") else cleaned
