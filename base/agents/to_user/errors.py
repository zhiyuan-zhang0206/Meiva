# meiva:note
# The one failure a reader distinguishes by type rather than by message: a byte
# budget, not a filesystem answer. Every other OSError and ValueError a read raises
# is classified by its own kind, so a raise site only names this class where the
# budget is the reason. The name states the state, not an error class, because the
# panel tells the reader what it could not show.
class ToUserFileTooLarge(ValueError):  # noqa: N818
    pass
