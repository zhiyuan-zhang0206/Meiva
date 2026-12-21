import fs from 'node:fs/promises';
import path from 'node:path';
import { createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';

const require = createRequire(new URL('../../ui/web/package.json', import.meta.url));
const { default: Ajv2020 } = require('ajv/dist/2020');
const { default: standaloneCode } = require('ajv/dist/standalone');
const { default: addFormats } = require('ajv-formats');

// meiva:note
// The web client validates host data at runtime with validators generated here from the same
// OpenAPI components as types-generated.ts, so a wire shape has one definition. A validator's
// `rows` are lists it leaves to their own row validator: a page checks its envelope and each row
// separately, so one bad row is left out instead of failing the page. The client reads tolerantly:
// it ignores additional fields on otherwise valid rows. The validators
// sit next to the host wire reader; `contracts/types.ts` exports each validated schema as `<Schema>Wire`.
// meiva:link scripts/codegen/docs/types.md
export const VALIDATORS = {
  validateAgentRoster: { schema: 'AgentRoster', rows: ['agents'] },
  validateAgentStepsSnapshot: { schema: 'AgentStepsSnapshot', rows: [] },
  validateLiveRosterAgent: { schema: 'LiveRosterAgent', rows: [] },
  validateLiveHostModel: { schema: 'LiveHostModel', rows: [] },
  validateTimelinePageV4: { schema: 'TimelinePageV4', rows: ['items'] },
  validateTimelineItemV4: { schema: 'TimelineItemV4', rows: [] },
  validateItemUpsertFrame: { schema: 'ItemUpsertFrame', rows: [] },
  validateItemDeltaFrame: { schema: 'ItemDeltaFrame', rows: [] },
  validateResyncFrame: { schema: 'ResyncFrame', rows: [] },
  validateTimelineStreamFrame: { schema: 'TimelineStreamFrame', rows: [] },
  validateNotification: { schema: 'Notification', rows: [] },
  validateNotificationSnapshot: { schema: 'NotificationSnapshot', rows: [], orderedTags: true },
  validatePendingQuestion: { schema: 'PendingQuestion', rows: [] },
  validateOpenQuestionsFeed: { schema: 'OpenQuestionsFeed', rows: [] },
  validateQuestionsChanged: { schema: 'QuestionsChanged', rows: [] },
  validateQuestionAnswerReceipt: { schema: 'QuestionAnswerReceipt', rows: [] },
  validateSendReceipt: { schema: 'SendReceipt', rows: [] },
  validateAttachedSendReceipt: { schema: 'AttachedSendReceipt', rows: [] },
  validateCompactQueuedReceipt: { schema: 'CompactQueuedReceipt', rows: [], closed: true },
  validateCancelTurnReceipt: { schema: 'CancelTurnReceipt', rows: [] },
  validateChatViewState: { schema: 'ChatViewState', rows: [] },
  validateChatViewReceipt: { schema: 'ChatViewReceipt', rows: [] },
  validateCommandsResponse: { schema: 'CommandsResponse', rows: [], closed: true },
  validateAuthAck: { schema: 'AuthAck', rows: [], closed: true },
  validateAuthCheck: { schema: 'AuthCheck', rows: [], closed: true },
  validateBrowserError: { schema: 'BrowserError', rows: [], closed: true },
  validateInboxSubmission: { schema: 'InboxSubmission', rows: [], closed: true },
  validateQuestionSubmission: { schema: 'QuestionSubmission', rows: [], closed: true },
  validateLabelSubmission: { schema: 'LabelSubmission', rows: [], closed: true },
  validateLabelResult: { schema: 'LabelResult', rows: [] },
  validateCreateAgentOptionsSnapshot: { schema: 'CreateAgentOptionsSnapshot', rows: [] },
  validateCreateAgentSubmission: { schema: 'CreateAgentSubmission', rows: [], closed: true },
  validateCreateAgentResult: { schema: 'CreateAgentResult', rows: [] },
  validateAgentInspectStatistics: { schema: 'AgentInspectStatistics', rows: [] },
  validateAgentCost: { schema: 'AgentCost', rows: [] },
  validateQuote: { schema: 'Quote', rows: [] },
  validateNodeStatusSnapshot: { schema: 'NodeStatusSnapshot', rows: [] },
  validateLiveHostUsage: { schema: 'LiveHostUsage', rows: [] },
  validateLiveSubscriptionBalances: { schema: 'LiveSubscriptionBalances', rows: [] },
  validateHostScheduleEntry: { schema: 'HostScheduleEntry', rows: [] },
  validateHostScheduleScopeIssue: { schema: 'HostScheduleScopeIssue', rows: [] },
  validateHostSchedulesSnapshot: { schema: 'HostSchedulesSnapshot', rows: [] },
  validateScheduleDeleteReply: { schema: 'ScheduleDeleteReply', rows: [] },
  validateScheduleRunView: { schema: 'ScheduleRunView', rows: [] },
  validateScheduleLogsView: { schema: 'ScheduleLogsView', rows: [] },
  validateWorkspaceDirListing: { schema: 'WorkspaceDirListing', rows: [] },
  validateWorkspaceFileResponse: { schema: 'WorkspaceFileResponse', rows: [] },
  validateWorkspaceFileChunk: { schema: 'WorkspaceFileChunk', rows: [] },
  validateWorkspaceDocumentResponse: { schema: 'WorkspaceDocumentResponse', rows: [] },
  validateAttachmentInfo: { schema: 'AttachmentInfo', rows: [] },
  validateAttachmentWindow: { schema: 'AttachmentWindow', rows: [] },
  validateAttachmentStaged: { schema: 'AttachmentStaged', rows: [] },
  validateAttachmentDiscarded: { schema: 'AttachmentDiscarded', rows: [] },
};
const FORMATS = {
  uuid: /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/,
  uuid4: /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/,
  uuid7: /^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/,
};

// Annotations do not validate; leaving them out keeps the shipped validators small.
const ANNOTATIONS = new Set(['title', 'description', 'examples', 'default', 'deprecated', 'discriminator']);

function normalize(schema, closed = false, inProperties = false) {
  if (Array.isArray(schema)) return schema.map((item) => normalize(item, closed));
  if (schema === null || typeof schema !== 'object') return schema;
  return Object.fromEntries(Object.entries(schema)
    .filter(([key, value]) => inProperties || !(ANNOTATIONS.has(key) || (!closed && key === 'additionalProperties' && value === false)))
    .map(([key, value]) => [key, key === '$ref' ? value.replace('#/components/schemas/', closed ? '#/$defs/closed_' : '#/$defs/') : normalize(value, closed, !inProperties && key === 'properties')]));
}

function withRows(schema, rows) {
  if (rows.length === 0) return schema;
  const properties = { ...schema.properties };
  for (const field of rows) {
    if (!(field in properties)) throw new Error(`${field} is not a field of the schema`);
    properties[field] = schema.required?.includes(field)
      ? { type: 'array' } : { anyOf: [{ type: 'array' }, { type: 'null' }] };
  }
  return { ...schema, properties };
}

export function generateValidators(openapi) {
  const components = normalize(openapi.components.schemas);
  const closedComponents = normalize(openapi.components.schemas, true);
  const ajv = new Ajv2020({
    code: { source: true, esm: false }, strict: true, allErrors: false,
    unicodeRegExp: true, formats: FORMATS,
  });
  addFormats(ajv, { mode: 'full', formats: ['date', 'date-time'], keywords: false });
  const schemas = { ...components, ...Object.fromEntries(
    Object.entries(closedComponents).map(([name, schema]) => [`closed_${name}`, schema]),
  ) };
  for (const [name, { schema, rows, closed }] of Object.entries(VALIDATORS)) {
    schemas[name] = withRows((closed ? closedComponents : components)[schema], rows);
  }
  ajv.addSchema({ $id: 'meiva', $defs: schemas });
  const refs = Object.fromEntries(Object.keys(VALIDATORS).map((name) => [name, `meiva#/$defs/${name}`]));
  let code = `// Generated by scripts/codegen/web-validators.mjs from ui/web/openapi.json — do not edit.\n${standaloneCode(ajv, refs)}\n`;
  code += `function meivaCompareCodePoints(left, right) {
  const a = Array.from(left);
  const b = Array.from(right);
  const length = Math.min(a.length, b.length);
  for (let index = 0; index < length; index += 1) {
    const x = a[index].codePointAt(0);
    const y = b[index].codePointAt(0);
    if (x !== y) return x < y ? -1 : 1;
  }
  return a.length === b.length ? 0 : a.length < b.length ? -1 : 1;
}
`;
  for (const [name, { schema, orderedTags }] of Object.entries(VALIDATORS)) {
    const orderedHosts = 'unavailable_hosts' in (components[schema].properties ?? {});
    if (!orderedTags && !orderedHosts) continue;
    const base = `${name}Base`;
    const exportPattern = new RegExp(`exports\\.${name} = (\\w+);`);
    const match = code.match(exportPattern);
    if (!match) throw new Error(`generated validator export for ${name} was not found`);
    code = code.replace(exportPattern, `const ${base} = ${match[1]};`);
    const ordered = orderedTags ? 'value.notifications.map((row) => row.tag)' : 'value.unavailable_hosts';
    code += `function ${name}(value) {
  if (!${base}(value)) {
    ${name}.errors = ${base}.errors;
    return false;
  }
  const lists = [${ordered}];
  ${orderedTags && orderedHosts ? 'lists.push(value.unavailable_hosts);' : ''}
  for (const values of lists) {
    for (let index = 1; index < values.length; index += 1) {
      if (meivaCompareCodePoints(values[index - 1], values[index]) >= 0) {
        ${name}.errors = [{ instancePath: "", message: values[index - 1] === values[index] ? "must be unique" : "must be sorted" }];
        return false;
      }
    }
  }
  ${name}.errors = null;
  return true;
}
exports.${name} = ${name};
`;
  }
  return code.replace(/^[ \t]+$/gm, "");
}

export function declareValidators(openapi) {
  const listType = (schema, row) => openapi.components.schemas[schema].required?.includes(row)
    ? `${row}: unknown[]` : `${row}?: unknown[] | null`;
  const lines = [
    '// Generated by scripts/codegen/web-validators.mjs from ui/web/openapi.json — do not edit.',
    `import type { ${Object.values(VALIDATORS).map(({ schema }) => `${schema}Wire`).sort().join(', ')} } from "@/lib/contracts/types";`,
    '',
    'export interface Validator<T> { (value: unknown): value is T; errors?: readonly { instancePath: string; message?: string }[] | null }',
    ...Object.entries(VALIDATORS).map(([name, { schema, rows }]) => rows.length === 0
      ? `export declare const ${name}: Validator<${schema}Wire>;`
      : `export declare const ${name}: Validator<Omit<${schema}Wire, ${rows.map((row) => `"${row}"`).join(' | ')}> & { ${rows.map((row) => listType(schema, row)).join('; ')} }>;`),
    '',
  ];
  return lines.join('\n');
}

async function main(argv) {
  const [input, output, ...extra] = argv;
  if (!input || !output || extra.length || !output.endsWith('.cjs')) {
    throw new Error('Usage: node web-validators.mjs INPUT.json OUTPUT.cjs');
  }
  const openapi = JSON.parse(await fs.readFile(input, 'utf8'));
  await fs.writeFile(output, generateValidators(openapi));
  await fs.writeFile(output.replace(/\.cjs$/, '.d.cts'), declareValidators(openapi));
}

if (import.meta.url === pathToFileURL(path.resolve(process.argv[1] ?? '')).href) {
  await main(process.argv.slice(2));
}
