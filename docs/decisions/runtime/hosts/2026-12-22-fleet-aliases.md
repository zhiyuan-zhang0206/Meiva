# Fleet aliases: every host agrees, no host is special

## Context

A fleet is a few hosts, each complete on its own, connected directly to each other. An Agent's inbox
and timeline belong to the host that runs it. An Agent alias, the small number such as #20, belongs
to no single host, and every host must give the same answer for it. The earlier mechanism showed the
gap:

- Each host held its own copy of the `agent_numbering` slot table. People copied it by hand and no
  code compared the copies. Two hosts with the same slot would issue the same alias twice.
- Slots let a host issue aliases offline, at the price of sparse ones: most reserved slots go unused
  and aliases grow large.
- Almost all aliases go to Agents the sidebar never shows.

Creating or running an Agent must never wait for another host. Its identity is a UUIDv7 made locally.
An alias is a name for people and may arrive later.

## Decision

**Every host holds the whole table.** `fleet_aliases` in `host.db` maps Agent UUID to alias. An alias
resolves from the local table, without asking a peer.

**A new alias needs every host.** A claim succeeds or fails as a whole:

1. Ask every peer for its table. A peer that does not answer fails the claim, and the error names it.
2. Take the union, and pick the smallest positive integer nobody holds. An Agent that already has an
   alias keeps it.
3. Reserve that alias on this host, then on every peer. Each host decides in its own transaction and
   refuses an alias that another Agent holds, or an Agent that holds another alias.
4. When every host has reserved it, settle it here, and tell the peers. Only then is it shown.

A failed claim releases what it reserved. A host that misses the release drops the reservation after
a minute. A settled entry is never changed or removed, also after the Agent is archived, so an alias
names one Agent for good.

**Why no alias is issued twice.** A claim settles only after every host reserved it, and it settles on
its own host first, only if that host still holds its reservation. For two conflicting claims to both
settle, each would have to start a full reservation lifetime after the other, which is impossible. Two
claims at the same time can both fail; each host then retries after a delay of its own, set by its
place in the sorted host names.

**Copying.** Once a minute each host copies the settled entries its peers have, then claims an alias
for each of its own Agents that should have one and has none. A new host gets the whole table this
way. While a host does not answer, the next round comes after a few seconds, then twice as long each
time, up to the minute. Nothing says whether a host starts a fleet or joins one. A host without
peers claims alone.

**Aliases.** One word in the code, on the wire and in the docs; "number" is retired for it.

- An Agent shown in the sidebar gets an alias automatically: at birth, or when the user shows it. A
  hidden Agent has none until it claims one with the `claim_alias` capability (SDK and MCP).
- Birth does not wait for a peer. `spawn`, `claim_identity` and the New Agent form return
  `alias: null` when the alias is not there yet. People and Agents see the label, or the UUID
  without one.
- A small alias says nothing about age. The sidebar orders by birth time from the UUIDv7, newest
  first. `list_agents` orders and pages by last activity, most recent first, with the UUID as the tie
  breaker.
- The Meiva Harness no longer takes its thread id from the alias. Existing threads keep their id.

**Releases.** Each host reports the release it runs. `meiva fleet status` and the web sidebar Status
popover show them and say when they differ. No target release is stored.

**Removed.** The `agent_numbering` document, slots, `host_agent_numbers`, `host_agent_number_head`,
learning aliases from peers, and the alias conflict error.

## Assumptions

- Each `host.json` lists every other host of the fleet. A host missing from a list is not asked, and
  could be given an alias that is already taken.
- A host clock does not jump by most of a minute during a claim.
- A host removed from the fleet for good is removed from every peer list. An alias that only it held
  can be issued again.

## Migration

One time, outside the repository, with a backup of each `host.db`. The table starts empty, and a host
starts claiming from 1 as soon as it runs, so the kept entries go in while every Host is stopped: the
Agents shown in the sidebar at that moment, with the aliases they have. All other
aliases go, and are free again. Old messages that name one of them no longer resolve.

## Alternatives rejected

- **One writer host that assigns every alias.** Simpler to write, and a new alias would need one host
  instead of all. The user rejected it: no host should be special the way a gateway is. A host that
  cannot be reached makes the claim fail, and nothing else waits for an alias.
- **Majority voting (Raft).** A majority of hosts must be online, and it adds a replicated log and
  elections for a low volume of claims.
- **Each host claims an alias and the loser of a conflict changes.** An alias could change after
  people have seen it.
- **Keep slots and compare the copies.** Safe, but aliases stay sparse and every new host needs a slot.
- **Signed membership, which was deleted earlier.** Hosts already trust the one fleet token.

## Consequences

- While any host is off or asleep, no new alias is issued anywhere. New Agents show without one
  until it is back. Turns and messages are not affected.
- The host list and schedule ownership stay in each `host.json`.
