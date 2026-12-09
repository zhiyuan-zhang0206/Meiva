-- The attention reminder is gone, and so is its note tag. Delete every note it ever delivered so no
-- timeline shows a marker the console can no longer name. The delivered text lived in these inbox
-- rows (an external harness's timeline marker is projected from the row; the CLI's own record of
-- the input is shown only when a row names it), and nothing else references them.
DELETE FROM inbound_messages
WHERE kind = 'system_note'
  AND payload ->> 'note_tag' = 'attention';
