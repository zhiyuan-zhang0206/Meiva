"""Label helpers shared by agent birth and the labeler."""


def spawn_prompt_with_label(prompt: str, label: str | None) -> str:
    """Append the initial label notice to a spawn prompt when a label exists."""
    return f"{prompt}\n\nYour label has been set to {label}." if label else prompt
