# Reusing attachment proof during live flush

After the record seal batches went live, a company-air SIGUSR2 sample caught
a Codex live flush waiting for the schema marker at the start of launch
attachment. The provider session already had an active record binding.
A failed live flush retries even if the file signature stays unchanged, so
each attempt paid the launch attachment and open-epoch queries again.

Live flush now checks the currently observed provider session using the same
resident attachment proof as turn startup. A matching binding skips launch
recovery, then proceeds through durable settlement. A changed or unproved
binding still uses launch recovery. This eliminates redundant exchanges
while preserving retries after a timeout or an incomplete seal.
