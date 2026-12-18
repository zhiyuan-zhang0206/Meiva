"use client";

import { NextIntlClientProvider } from "next-intl";

import messages from "../../messages/en";
import zhDeploy from "../../messages/zh/deploy.json";

const zhDeployMessages = { ...messages, common: { ...messages.common, ...zhDeploy } };

export function MessagesProvider({ children, deployLocale }: {
  children: React.ReactNode;
  deployLocale?: "en" | "zh";
}) {
  return (
    <NextIntlClientProvider locale="en" messages={deployLocale === "zh" ? zhDeployMessages : messages}>
      {children}
    </NextIntlClientProvider>
  );
}
