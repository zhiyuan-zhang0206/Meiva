-- The attention reminder note is retired and its NoteTag member removed. Close any attention
-- note still queued or handed to a harness so claim dispatch never meets a tag it cannot parse.
UPDATE inbound_messages
SET status = 'done'
WHERE kind = 'system_note'
  AND status IN ('pending', 'claimed')
  AND payload ->> 'note_tag' = 'attention';
