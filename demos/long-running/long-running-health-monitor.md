# Long-running agent for health reminders

The agent stays idle between daily reminders. Its schedule wakes it with a
message, and personal memory holds the record it needs on the next turn.

## Prompt

```
Set your label to "health-reminders" with meiva.self.set_label.
Create a daily schedule with meiva.schedules.cron("0 9 * * *", ...), using the
user's timezone and a message that wakes you for the daily reminder. Record the
schedule ID and the latest reminder in personal memory. Deliver the first
reminder now. On a scheduled wake, read the record, deliver the requested
reminder, update the record, and end the turn.
```

## Expected behavior

The user receives the first reminder during setup. On later days, the scheduled
message wakes the agent, which sends the daily reminder and returns to idle.
