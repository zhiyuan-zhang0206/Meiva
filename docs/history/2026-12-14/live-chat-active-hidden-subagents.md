# Use active hidden subagents in Live Chat

The Inspector and Sidebar activity badge now follow the same activity rule as
Original Meiva. A completed worker belongs in the conversation history. Keeping
it in the Inspector made the activity section disagree with the Sidebar badge.

Activity crosses Owner boundaries, so the relay joins current Owner observations
before it derives the badge and Inspector list. Propagation starts from observed
activity, so a cycle of otherwise idle agents stays idle. Visible children establish their
own activity boundary and retain their separate Sidebar lineage.
