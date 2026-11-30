import { useInfiniteQuery, type InfiniteData, type QueryKey } from "@tanstack/react-query";
import { useTranslations } from "next-intl";

import { Spinner } from "@/components/ui/spinner";
import type { AgentDirectoryPage } from "@/lib/contracts/types";
import { AGENT_DIRECTORY_QUERY_KEY } from "@/lib/fold/agents";
import { useApi } from "@/lib/transport/transport-context";

const PAGE_SIZE = 50;

export function useSidebarDirectory(
  scope: "terminated" | "all",
  enabled: boolean,
  { query = "", displayToUser }: { query?: string; displayToUser?: boolean } = {},
) {
  const api = useApi();
  return useInfiniteQuery<AgentDirectoryPage, Error, InfiniteData<AgentDirectoryPage>, QueryKey, number | null>({
    queryKey: [...AGENT_DIRECTORY_QUERY_KEY, scope, query, displayToUser ?? null],
    queryFn: ({ pageParam, signal }) =>
      api.listAgents({ scope, query, displayToUser, beforeId: pageParam ?? undefined, limit: PAGE_SIZE, signal }),
    initialPageParam: null,
    getNextPageParam: (page) => page.next_cursor ?? null,
    enabled,
    staleTime: Infinity,
    gcTime: 0,
  });
}

export function DirectoryControls({ directory }: { directory: ReturnType<typeof useSidebarDirectory> }) {
  const t = useTranslations("sidebar");
  if (directory.isFetching) {
    return <div className="grid place-items-center py-2"><Spinner label={t("loadingAgents")} /></div>;
  }
  if (!directory.isError && !directory.hasNextPage) return null;

  return (
    <button
      type="button"
      className="mx-3 my-1 rounded px-2 py-1 text-xs text-muted-foreground hover:bg-sidebar-accent hover:text-foreground"
      onClick={() => {
        if (directory.hasNextPage && (!directory.isError || directory.isFetchNextPageError)) {
          void directory.fetchNextPage();
        } else {
          void directory.refetch();
        }
      }}
    >
      {t(directory.isError ? "directoryRetry" : "directoryMore")}
    </button>
  );
}
