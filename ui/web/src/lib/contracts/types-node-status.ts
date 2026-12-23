import type { components } from "./types-generated";

type Schemas = components["schemas"];

export type NodeStatusObservation = Schemas["NodeStatusObservation"];
export type NodeSystemStatus = Schemas["NodeStatusSnapshot"];
export type LiveHostUsage = Schemas["LiveHostUsage"];
export type SubscriptionWindow = Schemas["SubscriptionWindow"];
export type SubscriptionBalance = Schemas["SubscriptionBalance"];
export type LiveSubscriptionBalances = Schemas["LiveSubscriptionBalances"];
