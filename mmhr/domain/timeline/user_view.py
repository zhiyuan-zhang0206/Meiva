"""Writes of the user's shown-or-hidden choice for one Agent (`user_chat_visibility`)."""

from sqlite3 import Connection


# meiva:note
# A hidden Agent has nothing unread. Whatever creates an unread message or a new question records
# the Agent as shown in the same transaction, and hiding marks everything read, so every reader of
# the choice agrees without looking at unread state or questions. An open question left from before
# the hide stays open and does not show the Agent again.
def write_user_choice(conn: Connection, *, shown: bool) -> None:
    _ = conn.execute(
        "INSERT INTO user_chat_visibility (singleton, hidden) VALUES (1, ?) "
        "ON CONFLICT(singleton) DO UPDATE SET hidden = excluded.hidden",
        (int(not shown),),
    )


def show_if_unread(conn: Connection, seq: int) -> None:
    """Show the Agent to the user if they have not read the message at `seq`."""
    _ = conn.execute(
        "INSERT INTO user_chat_visibility (singleton, hidden) SELECT 1, 0 WHERE ? > "
        "COALESCE((SELECT seen_seq FROM publication_read_state WHERE singleton = 1), 0) "
        "ON CONFLICT(singleton) DO UPDATE SET hidden = 0",
        (seq,),
    )
