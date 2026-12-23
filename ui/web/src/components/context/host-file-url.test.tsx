import { cleanup, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";

import { useHostFileUrl } from "@/lib/context/host-file-url";
import { renderWithBrowser } from "@/test-support/render";

function Observer({ read, wanted }: { read: () => Promise<Blob>; wanted: boolean }) {
  const { url, error } = useHostFileUrl("agent", "file", read, wanted);
  return <output data-testid={wanted ? "wanted" : "idle"}>{error?.message ?? url ?? ""}</output>;
}

afterEach(cleanup);

describe("useHostFileUrl", () => {
  // Two observers share one query; a refetch runs whichever observer's reader was set last.
  it("refetches with the reader while another observer of the same file is not asking", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const read = vi.fn(() => Promise.resolve(new Blob(["bytes"])));
    const observers = () => (
      <QueryClientProvider client={client}>
        <Observer read={read} wanted />
        <Observer read={read} wanted={false} />
      </QueryClientProvider>
    );
    const view = renderWithBrowser(observers());
    await vi.waitFor(() => expect(screen.getByTestId("wanted").textContent).toMatch(/^blob:/));

    // The idle observer renders last, as the path bar's clock made it do.
    view.rerender(observers());
    await client.invalidateQueries({ queryKey: ["host-file", "agent"] });

    expect(read).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId("wanted").textContent).toMatch(/^blob:/);
  });
});
