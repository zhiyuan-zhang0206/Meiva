import type {
  LiveHostUsage, LiveSubscriptionBalances,
  SubscriptionBalance, SubscriptionWindow,
} from "../../contracts/types";
import { ApiError } from "../api-error";
import {
  validateLiveHostUsage,
  validateLiveSubscriptionBalances,
} from "./wire-validators-generated.cjs";

function invalid(): never {
  throw new ApiError(502, "The node returned invalid Status data.");
}

export function readNodeUsage(value: unknown, hours: LiveHostUsage["window_hours"]): LiveHostUsage {
  if (!validateLiveHostUsage(value) || value.window_hours !== hours) return invalid();
  if (Date.parse(value.recording_since) > Date.parse(value.as_of)) return invalid();
  return { ...value, scope: value.scope ?? "live_host_usage" };
}

function validWindow(window: SubscriptionWindow, provider: SubscriptionBalance["provider"]): boolean {
  if (provider === "codex") return window.group === "default" && (window.name === "primary" || window.name === "secondary");
  if (provider === "claude") return window.group === "default" && (window.name === "session" || window.name === "weekly");
  return window.group !== "default" && (window.name === "session" || window.name === "weekly");
}

function validBalance(balance: SubscriptionBalance, asOf: string): boolean {
  const { observed_at: observed, expires_at: expires, windows } = balance;
  if (!balance.node.trim() || balance.node.length > 80) return false;
  if (observed == null || expires == null) {
    if (observed != null || expires != null || windows.length > 0) return false;
  } else if (!windows.length || Date.parse(observed) > Date.parse(asOf) || Date.parse(observed) >= Date.parse(expires)) {
    return false;
  }
  const slots = new Set<string>();
  for (const window of windows) {
    const slot = `${window.group}/${window.name}`;
    if (!validWindow(window, balance.provider) || slots.has(slot)) return false;
    slots.add(slot);
  }
  return true;
}

export function readNodeBalances(value: unknown): LiveSubscriptionBalances {
  if (!validateLiveSubscriptionBalances(value)) return invalid();
  const entries = value.entries;
  if (entries.length !== new Set(entries.map(({ provider, account }) => `${provider}/${account}`)).size) return invalid();
  if (!entries.every((entry) => validBalance(entry, value.observed_at))) return invalid();
  return { observed_at: value.observed_at, entries, unavailable_hosts: value.unavailable_hosts };
}
