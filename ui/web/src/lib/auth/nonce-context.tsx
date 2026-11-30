"use client";

// meiva:link ui/web/src/lib/auth/docs/content-security-policy.md

import { setNonce } from "get-nonce";
import { createContext, useContext, useInsertionEffect, type ReactNode } from "react";

const NonceContext = createContext<string | undefined>(undefined);

export function NonceProvider({ value, children }: { value?: string; children: ReactNode }) {
  useInsertionEffect(() => {
    setNonce(value ?? "");
    return () => setNonce("");
  }, [value]);
  return <NonceContext.Provider value={value}>{children}</NonceContext.Provider>;
}

export function useNonce(): string | undefined {
  return useContext(NonceContext);
}
