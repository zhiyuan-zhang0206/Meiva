# Sending a message

A message is on screen from the click. The composer empties at once and stays usable, with no
spinner and no lock, and the message the page draws is the first stage of its timeline row, not a
second list.

## One message, three stages

1. **Sent by this page.** `lib/state/local-sends.ts` holds it, under the `browser_send_id` its row
   will carry (the browser operation-key prefix plus the client message ID). It lives in memory only.
2. **Held by the host, unread.** The row arrives on the stream or a tail read, with status
   `pending` and the same `browser_send_id`. It takes the local message's place. The row may arrive
   before the `POST` answers.
3. **Read by a turn.** The Host shows the inbox row at the position where the harness took it
   into context. When the record is projected, the same row turns `completed`.

The timeline keys a user message by its `browser_send_id`, so it is one element through all three
stages. The live position belongs to the preview. The message text and ID still come from the
inbox row.

## Where an unread message stands

`app/live-conversation/timeline/message-placement.ts` (`placeMessages`) decides, with one rule for
stages 1 and 2, so a refreshed page and another device show the same:

- A turn that began before the message was sent and is still running: a user message waits in the
  Dock's Pending panel until the harness takes it. A peer message or other pending note stays
  visible after that turn's work. Once taken, the input appears between the corresponding steps.
- Otherwise (the agent is idle, or the running turn started after the send): it is in the message
  list and looks like a read message. It stands after the work of turns that began before it was
  sent and ahead of what began later.

The running turn's start is `turn_started_at`, carried by the timeline page and the `run_state`
frame. It is the start on the host's open turn record. A Bridge can report a session as working
before it records the turn: Claude Code's and Antigravity's hold the input until the first reply,
and Codex's turn opens without a time. Until then the start is when the Host first saw the session
at work (`SeenTurnStarts`), which the recorded start then replaces. A Bridge reports on a sweep of
a few seconds, so a message sent before the first report is listed until the record arrives.

An unread message also counts as active work, so the working block shows as soon as an idle agent
is sent something.

## Sending while files upload

Send and Enter work while attachments are still uploading (not while one has failed). The message
is drawn at once with a spinner on each file still on its way, and it is posted, once, when they
are all up. The composer is free meanwhile, and switching to another conversation or route changes
nothing: the uploads and the send belong to the page, not to the composer. Until it is posted no
turn can be working on it, so it shows no working block.

If any file fails to upload, nothing is posted: the message goes back to the composer with a
`didn't upload` error naming the file. Files that did upload stay uploaded, and the failed one has
its retry button.

If the Host reports an unavailable attachment during send, the text and files return to the
composer. The returned files need to be retried or removed before Send is enabled again.

A file goes up in parts of 256 KiB (`CHUNK_BYTES`, generated for the browser as
`ATTACHMENT_PART_BYTES`), one after another, and a part is some 350 KB on the wire. The bounds that
follow from it:

- One part has to arrive within the 60 second stall limit: about 6 KB/s of upload for one file.
  Files upload at the same time and share the link, so `n` of them need `n` times that.
- When another Host has the agent, it has 10 seconds to receive the whole call: about 35 KB/s
  between the two Hosts.

## Order and failure

Messages of one agent are posted one after another, so the host takes them in the order sent: a
later message waits for an earlier one's uploads and `POST`. Other agents are not affected. Neither
wait is unbounded. An upload that goes 60 seconds without the host taking another part fails
(`UPLOAD_STALL_MS`); one that keeps moving is waited for. A `POST` that does not answer within 30
seconds fails, counted from the `POST`, not from the click. Either failure lets the next message go.

A failed send leaves the list, and its text, quote and attachments go back into the composer, ahead
of anything typed meanwhile, with a short error that tells apart an unreachable machine, a refusal
(with the server's words), an answer that never came and an expired sign-in. Nothing is stored or resent. If the row already
arrived, the message was taken and the error is ignored.

A lost or late answer does not say whether the host took the message. When a row with a failed
send's `browser_send_id` appears later, the error is withdrawn, and the returned text, quote and
attachments leave the composer if nothing there was edited since
(`components/conversation/returned-draft.ts`). An edited draft stays as it is.

A returned message sent again unchanged (text, quote and attachments) keeps its client message ID.
The host's unique operation key then answers with the message it already holds instead of storing
a second one. Any change gives it a new ID. The IDs are in memory, so after a page reload a restored
draft is sent as new.

While a send is unfinished, or a failed one has not reached a composer, a deploy does not reload
the page, and closing or reloading the tab asks for the browser's leave confirmation
(`components/shell/use-leave-warning.ts`). Confirming it loses the message: nothing is written to
disk and nothing is retried later.
