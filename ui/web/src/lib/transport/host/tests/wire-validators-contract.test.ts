import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import Ajv2020 from "ajv/dist/2020";
import addFormats from "ajv-formats";
import { describe, expect, it } from "vitest";

import * as validators from "../wire-validators-generated.cjs";
import type { Validator } from "../wire-validators-generated.cjs";

interface JsonSchema {
  readonly $ref?: string;
  readonly type?: string;
  readonly const?: unknown;
  readonly enum?: readonly unknown[];
  readonly properties?: Record<string, JsonSchema>;
  readonly required?: readonly string[];
  readonly items?: JsonSchema;
  readonly minItems?: number;
  readonly maxItems?: number;
  readonly minLength?: number;
  readonly maxLength?: number;
  readonly minimum?: number;
  readonly exclusiveMinimum?: number;
  readonly maximum?: number;
  readonly exclusiveMaximum?: number;
  readonly pattern?: string;
  readonly format?: string;
  readonly additionalProperties?: boolean;
  readonly anyOf?: readonly JsonSchema[];
  readonly oneOf?: readonly JsonSchema[];
  readonly allOf?: readonly JsonSchema[];
  readonly if?: JsonSchema;
  readonly then?: JsonSchema;
  readonly else?: JsonSchema;
  readonly not?: JsonSchema;
}

const OPENAPI = JSON.parse(
  readFileSync(resolve(process.cwd(), "openapi.json"), "utf8"),
) as { components: { schemas: Record<string, JsonSchema> } };

const ANNOTATIONS = new Set([
  "title",
  "description",
  "examples",
  "default",
  "deprecated",
  "discriminator",
]);

const CLOSED_VALIDATORS = new Set([
  "validateCompactQueuedReceipt",
  "validateCommandsResponse",
  "validateAuthAck",
  "validateAuthCheck",
  "validateBrowserError",
  "validateInboxSubmission",
  "validateHostMessageQuote",
  "validateHostFileQuote",
  "validateQuestionSubmission",
  "validateLabelSubmission",
  "validateForkSubmission",
  "validateCreateAgentSubmission",
]);

const ROW_FIELDS: Record<string, readonly string[]> = {
  validateAgentRoster: ["agents"],
  validateTimelinePageV4: ["items"],
};

const FORMATS = {
  uuid: /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/,
  uuid4: /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/,
  uuid7: /^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/,
};

const ORDERED_TAGS = new Set(["validateNotificationSnapshot"]);

function normalize(schema: unknown, closed = false, inProperties = false): unknown {
  if (Array.isArray(schema)) return schema.map((item) => normalize(item, closed));
  if (schema === null || typeof schema !== "object") return schema;
  return Object.fromEntries(
    Object.entries(schema as Record<string, unknown>)
      .filter(
        ([key, value]) =>
          inProperties ||
          !(ANNOTATIONS.has(key) || (!closed && key === "additionalProperties" && value === false)),
      )
      .map(([key, value]) => [
        key,
        key === "$ref" && typeof value === "string"
          ? value.replace("#/components/schemas/", closed ? "#/$defs/closed_" : "#/$defs/")
          : normalize(value, closed, !inProperties && key === "properties"),
      ]),
  );
}

function withRows(schema: JsonSchema, rows: readonly string[]): JsonSchema {
  if (rows.length === 0) return schema;
  const properties = { ...schema.properties };
  for (const field of rows) {
    properties[field] = schema.required?.includes(field)
      ? { type: "array" }
      : { anyOf: [{ type: "array" }, { type: "null" }] };
  }
  return { ...schema, properties };
}

const VALIDATOR_NAMES = Object.keys(validators).filter((name) => name.startsWith("validate"));

function buildAjvValidators(): Map<string, (value: unknown) => boolean> {
  const open = normalize(OPENAPI.components.schemas) as Record<string, JsonSchema>;
  const closed = normalize(OPENAPI.components.schemas, true) as Record<string, JsonSchema>;
  const ajv = new Ajv2020({
    strict: true,
    allErrors: false,
    unicodeRegExp: true,
    formats: FORMATS,
  });
  addFormats(ajv, { mode: "full", formats: ["date", "date-time"], keywords: false });
  const defs: Record<string, JsonSchema> = {
    ...open,
    ...Object.fromEntries(Object.entries(closed).map(([name, s]) => [`closed_${name}`, s])),
  };
  const map = new Map<string, (value: unknown) => boolean>();
  for (const name of VALIDATOR_NAMES) {
    const schemaName = name.replace(/^validate/, "");
    const isClosed = CLOSED_VALIDATORS.has(name);
    const rows = ROW_FIELDS[name] ?? [];
    defs[name] = withRows((isClosed ? closed : open)[schemaName], rows);
  }
  ajv.addSchema({ $id: "meiva", $defs: defs });
  for (const name of VALIDATOR_NAMES) {
    const fn = ajv.getSchema(`meiva#/$defs/${name}`);
    if (!fn) throw new Error(`missing Ajv validator for ${name}`);
    map.set(name, (value: unknown) => Boolean(fn(value)));
  }
  return map;
}

function getValidator(name: string): Validator<unknown> {
  return (validators as unknown as Record<string, Validator<unknown>>)[name];
}

function sampleString(schema: JsonSchema): string {
  if (schema.format === "uuid") return "01950000-0000-4000-8000-000000000001";
  if (schema.format === "uuid4") return "01950000-0000-4000-8000-000000000001";
  if (schema.format === "uuid7") return "01950000-0000-7000-8000-000000000001";
  if (schema.format === "date-time") return "2026-12-25T08:00:00Z";
  if (schema.format === "date") return "2026-12-25";
  if (schema.pattern) {
    if (schema.pattern.includes("1-9")) return "1";
    if (schema.pattern.includes("0-9a-f")) return "a".repeat(64);
    if (schema.pattern.includes("shell|harness")) return "shell:abc";
    if (schema.pattern.includes("Z|\\+00:00")) return "2026-12-25T08:00:00Z";
    return "abc";
  }
  const len = Math.max(schema.minLength ?? 0, 1);
  return "a".repeat(Math.min(len, schema.maxLength ?? len));
}

function sampleFor(schema: JsonSchema, seen = new Set<string>()): unknown {
  if (schema.$ref) {
    const name = schema.$ref.replace("#/components/schemas/", "");
    if (seen.has(name)) return null;
    const next = new Set(seen);
    next.add(name);
    return sampleFor(OPENAPI.components.schemas[name], next);
  }
  if (schema.const !== undefined) return schema.const;
  if (schema.enum !== undefined) return schema.enum[0];
  if (schema.anyOf) return sampleFor(schema.anyOf[0], seen);
  if (schema.oneOf) return sampleFor(schema.oneOf[0], seen);
  if (schema.type === "null") return null;
  if (schema.type === "boolean") return true;
  if (schema.type === "integer") {
    if (schema.exclusiveMinimum !== undefined) return schema.exclusiveMinimum + 1;
    return schema.minimum ?? 1;
  }
  if (schema.type === "number") {
    if (schema.exclusiveMinimum !== undefined) return schema.exclusiveMinimum + 0.5;
    return schema.minimum ?? 1;
  }
  if (schema.type === "string") return sampleString(schema);
  if (schema.type === "array") {
    const count = schema.minItems ?? 0;
    return schema.items
      ? Array.from({ length: count }, () => sampleFor(schema.items!, seen))
      : [];
  }
  if (schema.type === "object" || schema.properties) {
    const out: Record<string, unknown> = {};
    for (const key of schema.required ?? []) {
      const prop = schema.properties?.[key];
      out[key] = prop ? sampleFor(prop, seen) : null;
    }
    return out;
  }
  return null;
}

describe("generated wire validators parity with Ajv2020", () => {
  const ajvMap = buildAjvValidators();

  it("matches Ajv2020 on base values and common edge mutations across all validators", () => {
    for (const name of VALIDATOR_NAMES) {
      const schemaName = name.replace(/^validate/, "");
      const rawSchema = OPENAPI.components.schemas[schemaName];
      const base = sampleFor(rawSchema);
      const generated = getValidator(name);
      const ajvCheck = ajvMap.get(name)!;

      const cases: unknown[] = [
        base,
        null,
        undefined,
        0,
        "",
        [],
        {},
        Object.create(null),
      ];
      if (base !== null && typeof base === "object" && !Array.isArray(base)) {
        const obj = base as Record<string, unknown>;
        cases.push({ ...obj, __extra_field__: 123 });
        cases.push({ ...obj, toString: 123 });
        for (const key of Object.keys(obj)) {
          const omitted = { ...obj };
          Reflect.deleteProperty(omitted, key);
          cases.push(omitted);
          cases.push({ ...obj, [key]: null });
          cases.push({ ...obj, [key]: Number.NaN });
          cases.push({ ...obj, [key]: Number.POSITIVE_INFINITY });
          cases.push({ ...obj, [key]: 1.5 });
          cases.push({ ...obj, [key]: "2026-02-30T08:00:00Z" });
          cases.push({ ...obj, [key]: "" });
          cases.push({ ...obj, [key]: "\u{1F600}".repeat(201) });
        }
      }

      for (const candidate of cases) {
        const want = ajvCheck(candidate);
        const got = generated(candidate);
        expect(got, `${name} disagreed with Ajv2020 on ${JSON.stringify(candidate)}`).toBe(want);
        if (!got) {
          expect(generated.errors?.length, `${name} must populate errors on rejection`).toBeGreaterThan(0);
          expect(typeof generated.errors?.[0]?.instancePath).toBe("string");
          expect(typeof generated.errors?.[0]?.message).toBe("string");
        } else {
          expect(generated.errors).toBeNull();
        }
      }
    }
  });

  it("enforces AgentStepsSnapshot if/then/else and BrowserError not identically to Ajv2020", () => {
    const step = {
      title: "Do work",
      status: "pending",
      status_changed_at: "2026-12-25T08:00:00Z",
    };
    const stepsCases = [
      { goal: null, steps: [], updated_at: null, max_visible_items: 6 },
      { goal: "Ship it", steps: [step], updated_at: "2026-12-25T08:00:00Z", max_visible_items: 6 },
      { goal: null, steps: [step], updated_at: null, max_visible_items: 6 },
      { goal: "Orphan goal", steps: [], updated_at: null, max_visible_items: 6 },
      { goal: "\u{1F600}".repeat(200), steps: [step], updated_at: null, max_visible_items: 6 },
      { goal: "\u{1F600}".repeat(201), steps: [step], updated_at: null, max_visible_items: 6 },
      { goal: "Bad date", steps: [step], updated_at: "2026-02-30T08:00:00Z", max_visible_items: 6 },
      { goal: "Bad max", steps: [step], updated_at: null, max_visible_items: 31 },
      { goal: "Float max", steps: [step], updated_at: null, max_visible_items: 6.5 },
      { goal: "Int float", steps: [step], updated_at: null, max_visible_items: 6.0 },
    ];
    for (const value of stepsCases) {
      expect(validators.validateAgentStepsSnapshot(value)).toBe(
        ajvMap.get("validateAgentStepsSnapshot")!(value),
      );
    }

    const errorCases = [
      { error: "boom", code: null, retryable: false },
      { error: null, code: "quote_unavailable", retryable: null },
      { error: null, code: null, retryable: false },
      {},
      { error: "boom", extra: true },
    ];
    for (const value of errorCases) {
      expect(validators.validateBrowserError(value)).toBe(
        ajvMap.get("validateBrowserError")!(value),
      );
    }
  });

  it("enforces closed mode, rows tolerance, and prototype-safe keys", () => {
    const compactBase = { kind: "compact_queued", agent: "01950000-0000-7000-8000-000000000001", operation_key: "op-1" };
    expect(validators.validateCompactQueuedReceipt(compactBase)).toBe(
      ajvMap.get("validateCompactQueuedReceipt")!(compactBase),
    );
    expect(validators.validateCompactQueuedReceipt({ ...compactBase, extra: 1 })).toBe(false);
    expect(validators.validateCompactQueuedReceipt(JSON.parse(`{"kind":"compact_queued","agent":"01950000-0000-7000-8000-000000000001","operation_key":"op-1","__proto__":1}`))).toBe(false);

    const openRoster = { agents: [{ broken: true }], unavailable_hosts: ["a", "b"], future_field: true };
    expect(validators.validateAgentRoster(openRoster)).toBe(true);
    expect(validators.validateAgentRoster({ agents: [], unavailable_hosts: ["b", "a"] })).toBe(false);
    expect(validators.validateAgentRoster.errors?.[0]?.message).toBe("must be sorted");
    expect(validators.validateAgentRoster({ agents: [], unavailable_hosts: ["a", "a"] })).toBe(false);
    expect(validators.validateAgentRoster.errors?.[0]?.message).toBe("must be unique");
    expect(validators.validateAgentRoster({ agents: [], unavailable_hosts: ["\uffff", "\u{10000}"] })).toBe(true);
    expect(validators.validateAgentRoster.errors).toBeNull();
  });

  it("rejects duplicate tags and clears errors after a subsequent valid call", () => {
    const fixture = JSON.parse(
      readFileSync(
        resolve(process.cwd(), "../../base/api_contracts/tests/fixtures/notifications.json"),
        "utf8",
      ),
    ) as { snapshots: { name: string; snapshot: { notifications: Record<string, unknown>[] } }[] };
    const first = fixture.snapshots.find((c) => c.name === "unread_with_alias")!.snapshot.notifications[0];
    expect(
      validators.validateNotificationSnapshot({ notifications: [first, first], unavailable_hosts: [] }),
    ).toBe(false);
    expect(validators.validateNotificationSnapshot.errors?.[0]?.message).toBe("must be unique");
    expect(
      validators.validateNotificationSnapshot({ notifications: [first], unavailable_hosts: [] }),
    ).toBe(true);
    expect(validators.validateNotificationSnapshot.errors).toBeNull();
    expect(ORDERED_TAGS.has("validateNotificationSnapshot")).toBe(true);
  });
});
