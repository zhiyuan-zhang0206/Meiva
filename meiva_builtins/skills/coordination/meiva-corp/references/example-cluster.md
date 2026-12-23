# Example cluster — a sanitized reference instance

This is a sample instantiation of the `meiva-corp` template, written
so a stranger could read it: it holds no user-identifying details (name, email,
relationships, health), and agent ids are illustrative placeholders
(#101...). Use it as a worked example of how the template's roles and rules
map onto an actual fleet.

> The example contains no private user data. A cluster's role assignments and
> task lists live in its own memory pool (not in the repo).

## Organization

```
CEO #101
├── Corp division — project leads, each reporting directly to the CEO
│   ├── Flagship product lead      #102   (P0)
│   ├── Intelligence lead          #103   (project lead; internal fan-out
│   │                                      to a finder pool, weekly report)
│   ├── Project B                  #104/#105  (dormant)
│   ├── Project C                  #106   (dormant)
│   └── Project D                  #107/#108  (dormant)
├── Personal services — always-on, serve the user directly
│   ├── Butler                     #109
│   ├── Physical health lead       #110
│   ├── Mental health lead         #111
│   └── Philosopher                (planned; absorbs the User Proxy in
│                                   the light configuration)
└── Shared infra — CEO-owned; consulted, not reported to
    ├── Cluster User           #112   (only executor of rollouts)
    ├── Finance Lead               #113
    └── Memory Steward             #114
```

## How this instance mapped the template

- **Terminology pinned**: roles are "lead" (owns a project) vs "PoC"
  (consulted, not reported to).
- **Reframe roles in place**: a role changes by updating the existing agent's
  role and label, and overlapping infra domains fold into one role.
- **Shared infra parented to the CEO**: Cluster User and Memory Steward report
  to the CEO directly — shared infrastructure must not hang under one project.
- **Dormant roster**: paused projects keep their roles on the roster;
  the existing lead resumes in response to a message.
- **Recovery ring**: every long-lived node has exactly one recovery buddy;
  buddies form a ring; the CEO closes the loop.
- **Direct communication**: cross-role alignment is direct `send_message` +
  shared memory; the CEO relays nothing.
- **Deployment discipline**: cluster rollouts are executed by the Cluster
  User alone; no other agent triggers one on its own.

## Role lifecycle in practice

| Event | What this cluster does |
|---|---|
| New project starts | Spawn one lead fresh, assign P0–P3 priority |
| Project pauses | Mark role **dormant** (lead idle, role on roster) |
| Project restarts | Message the dormant lead |
| Infra role changes hands | Outgoing agent spawns the successor; mutual handoff via files before stepping down |
| Load grows | Cluster User proposes a dedicated Resource Monitor instead of overloading itself |
| User presence grows | User Proxy may split out of the Philosopher into its own agent |

## Division rules recap

| | Project roles | Personal services |
|---|---|---|
| Trigger | CEO assignment / roadmap | Life events (calendar, health data, conversation) |
| Cadence | P0–P3 priorities, pausable | always-on, never off, low interruption |
| Deliverable | Ships outward / product value | Serves the user directly, no outward delivery |
| Reports to | CEO | The user directly |
