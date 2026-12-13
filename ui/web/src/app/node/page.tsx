"use client";

import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { useState, type SubmitEvent } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { NativeSelect } from "@/components/ui/native-select";
import { cn } from "@/lib/format/utils";
import { FLEX, FLEX_1, FLEX_COL, MIN_W_0 } from "@/lib/layout/layout";
import { systemHttpTransport } from "@/lib/transport/system-transport";

import { createNodeClient, NodeRequestError, type NodeClient } from "./api";
import { NodeConversation } from "./conversation";
import { NodeHistory } from "./history";
import type { PendingSendIO } from "./pending-send";

function browserSendJournal(): PendingSendIO | null {
  try { return { storage: window.sessionStorage, subtle: crypto.subtle }; } catch { return null; }
}

export default function NodePage() {
  const t = useTranslations("node");
  const [token, setToken] = useState("");
  const [session, setSession] = useState<{ client: NodeClient; queries: QueryClient; journalIO: PendingSendIO | null }>();

  function connect(event: SubmitEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!token.trim()) return;
    setSession({
      client: createNodeClient(token.trim(), systemHttpTransport()),
      queries: new QueryClient({ defaultOptions: { queries: { retry: false } } }),
      journalIO: browserSendJournal(),
    });
    setToken("");
  }

  function disconnect() {
    session?.queries.clear();
    setSession(undefined);
  }

  return (
    <main id="main-content" className={cn("mx-auto w-full max-w-4xl gap-5 px-4 py-7 sm:px-8", FLEX, FLEX_1, FLEX_COL)}>
      <header className={cn("items-center justify-between gap-4 border-b border-border pb-4", FLEX)}>
        <h1 className="text-lg font-semibold">{t("title")}</h1>
        {session && (
          <Button variant="outline" onClick={disconnect}>{t("disconnect")}</Button>
        )}
      </header>
      {session ? (
        <QueryClientProvider client={session.queries}>
          <NodeRoster client={session.client} journalIO={session.journalIO} />
        </QueryClientProvider>
      ) : (
        <form className={cn("max-w-sm items-start gap-3", FLEX, FLEX_COL)} autoComplete="off" onSubmit={connect}>
          <label htmlFor="node-token" className="text-sm font-medium">{t("token")}</label>
          <Input
            id="node-token"
            type="password"
            autoComplete="off"
            required
            value={token}
            onChange={(event) => setToken(event.currentTarget.value)}
          />
          <Button type="submit">{t("connect")}</Button>
        </form>
      )}
    </main>
  );
}

function NodeRoster({ client, journalIO }: { readonly client: NodeClient; readonly journalIO: PendingSendIO | null }) {
  const t = useTranslations("node");
  const [selected, setSelected] = useState("");
  const roster = useQuery({
    queryKey: ["node", "roster"],
    queryFn: ({ signal }) => client.roster(signal),
  });

  if (roster.isPending) return <p role="status">{t("loadingAgents")}</p>;
  if (roster.isError) {
    const unauthorized = roster.error instanceof NodeRequestError && roster.error.status === 401;
    return (
      <div className="space-y-3">
        <p role="alert">{t(unauthorized ? "invalidToken" : "rosterUnavailable")}</p>
        {!unauthorized && <Button onClick={() => void roster.refetch()}>{t("refresh")}</Button>}
      </div>
    );
  }

  const agents = roster.data.agents;
  const archived = roster.data.archived_agents;
  const archive = archived.find((agent) => agent === selected);
  const agent = archive === undefined ? agents.find((entry) => entry.agent === selected) ?? agents.at(0) : undefined;
  const selectedAgent = agent?.agent ?? archive ?? archived.at(0);
  if (!selectedAgent) return <p role="status">{t("emptyRoster")}</p>;

  return (
    <>
      <div className={cn("gap-2", FLEX, FLEX_COL, MIN_W_0)}>
        <label htmlFor="node-agent" className="text-sm font-medium">{t("agent")}</label>
        <NativeSelect id="node-agent" value={selectedAgent} onChange={(event) => setSelected(event.currentTarget.value)}>
          {agents.map((entry) => (
            <option key={entry.agent} value={entry.agent}>{entry.agent}</option>
          ))}
          {archived.map((id) => (
            <option key={id} value={id}>{t("archivedAgent", { id })}</option>
          ))}
        </NativeSelect>
        {agent && (
          <p className="text-sm text-muted-foreground">{t("owner", { node: agent.node, generation: agent.generation })}</p>
        )}
      </div>
      {agent && <NodeConversation agent={agent.agent} client={client} journalIO={journalIO} />}
      <NodeHistory key={selectedAgent} agent={selectedAgent} client={client} archive={agent === undefined} />
    </>
  );
}
