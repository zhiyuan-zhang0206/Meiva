import { cleanup, render, screen } from "@testing-library/react";
import { useTranslations } from "next-intl";
import { afterEach, describe, expect, it } from "vitest";

import { MessagesProvider } from "./messages-provider";

function Probe() {
  const t = useTranslations("login");
  return <span>{t("signIn")}</span>;
}

afterEach(cleanup);

describe("MessagesProvider", () => {
  it("renders the English catalog", () => {
    render(
      <MessagesProvider>
        <Probe />
      </MessagesProvider>,
    );
    expect(screen.getByText("Sign in")).toBeTruthy();
  });
});
