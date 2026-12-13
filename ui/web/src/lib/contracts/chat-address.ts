export type AgentUuid = `${string}-${string}-${string}-${string}-${string}`;

export function isAgentUuid(value: unknown): value is AgentUuid {
  return typeof value === "string" && value.length === 36 &&
    /^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(value);
}
