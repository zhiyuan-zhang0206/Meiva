# Admit prompts while Antigravity schedules are armed

An Antigravity turn can publish its reply from the transcript before the ACP
echo arrives. The wait for the next prompt also held the old peer for any
pending schedule. A background turn that armed a future timer and left an
outstanding echo could therefore leave delivery waiting for the timer to run.

Retiring the peer immediately would drop its process-owned schedule. Keep it
and use the transcript to attribute any overlapping output. Only a due or
returned timer has a reply to wait for. Expiry stays with the transcript
watcher because it checks for newly recorded progress before retiring a
silent peer.

The subsequent [Connect task activity decision](antigravity-connect-task-activity.md) removes the due-timer wait and silence retirement after the agy 1.6.5 probes.
