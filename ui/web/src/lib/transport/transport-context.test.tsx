// meiva:note
// The provider is the only way to the client: a reader rendered outside it must fail
// loudly. Quietly borrowing the app's own host client is the failure this guards against --
// a page would answer from production data while the test believes it supplied a fake.
import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { transport } from "@/lib/transport/tests/fake-api";

import type { Api } from "./api";
import { ApiProvider, useApi } from "./transport-context";

function Probe({ onClient }: { onClient: (client: Api) => void }) {
  onClient(useApi());
  return null;
}

afterEach(cleanup);

describe("useApi", () => {
  it("hands the provided client to the reader", () => {
    const client: Api = transport;
    const seen: Api[] = [];
    render(
      <ApiProvider api={client}>
        <Probe onClient={(provided) => seen.push(provided)} />
      </ApiProvider>,
    );
    expect(seen).toEqual([client]);
  });

  it("throws without a provider instead of borrowing the app's client", () => {
    expect(() => render(<Probe onClient={() => undefined} />)).toThrow(
      "useApi must be used inside <ApiProvider>",
    );
  });
});
