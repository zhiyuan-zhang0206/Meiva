from base.api_contracts.user_delivery import UserDeliveryMode

# meiva:note
# Members hidden from `meiva.help()` by runtime posture rather than removed from the surface:
# external harnesses do not own the native loop (`attach`, `compact`), and `meiva.ui.publish` is
# only active in `sdk` user-delivery mode (`prefix` and `naive` deliver through assistant text).
HARNESS_HIDDEN_SELF_MEMBERS: frozenset[str] = frozenset(
    {
        "meiva.self.attach",
        "meiva.self.compact",
    }
)

NON_SDK_DELIVERY_HIDDEN_UI_MEMBERS: frozenset[str] = frozenset(
    {
        "meiva.ui.publish",
    }
)


def delivery_hidden_members(user_delivery_mode: str | None) -> frozenset[str]:
    if user_delivery_mode is None:
        return frozenset()
    return (
        frozenset()
        if UserDeliveryMode(user_delivery_mode) is UserDeliveryMode.SDK
        else NON_SDK_DELIVERY_HIDDEN_UI_MEMBERS
    )
