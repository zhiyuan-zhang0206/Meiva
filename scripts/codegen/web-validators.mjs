import fs from 'node:fs/promises';
import path from 'node:path';
import { createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';

const require = createRequire(new URL('../../ui/web/package.json', import.meta.url));
const { default: Ajv2020 } = require('ajv/dist/2020');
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
  validateForkSubmission: { schema: 'ForkSubmission', rows: [], closed: true },
  validateForkResult: { schema: 'ForkResult', rows: [] },
  validateCreateAgentOptionsSnapshot: { schema: 'CreateAgentOptionsSnapshot', rows: [] },
  validateCreateAgentSubmission: { schema: 'CreateAgentSubmission', rows: [], closed: true },
  validateCreateAgentResult: { schema: 'CreateAgentResult', rows: [] },
  validateAgentInspectStatistics: { schema: 'AgentInspectStatistics', rows: [] },
  validateAgentCost: { schema: 'AgentCost', rows: [] },
  validateQuote: { schema: 'Quote', rows: [] },
  validateHostMessageQuote: { schema: 'HostMessageQuote', rows: [], closed: true },
  validateHostFileQuote: { schema: 'HostFileQuote', rows: [], closed: true },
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

const KNOWN_KEYWORDS = new Set([
  '$ref', 'type', 'properties', 'required', 'additionalProperties',
  'items', 'minItems', 'maxItems',
  'anyOf', 'oneOf', 'allOf', 'if', 'then', 'else', 'not',
  'enum', 'const',
  'minimum', 'maximum', 'exclusiveMinimum', 'exclusiveMaximum',
  'minLength', 'maxLength', 'pattern', 'format',
]);
const AJV_FORMATS = new Set(['date', 'date-time']);

function isPrimitive(value) {
  return value === null || typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean';
}

function compileValidators(schemas, components) {
  const regexIds = new Map();
  const defIds = new Map();
  const defOrder = [];

  const regexId = (pattern) => {
    let id = regexIds.get(pattern);
    if (id === undefined) {
      id = `R${regexIds.size}`;
      regexIds.set(pattern, id);
    }
    return id;
  };
  const defId = (ref) => {
    const prefix = '#/$defs/';
    if (!ref.startsWith(prefix)) throw new Error(`Unsupported $ref: ${ref}`);
    const name = ref.slice(prefix.length);
    if (!(name in schemas)) throw new Error(`Unresolved $ref: ${ref}`);
    let id = defIds.get(name);
    if (id === undefined) {
      id = `D${defIds.size}`;
      defIds.set(name, id);
      defOrder.push(name);
    }
    return id;
  };

  function emit(schema, v, p, s) {
    if (schema === true) return 'true';
    if (schema === false) return `E(${p},"invalid",${s})`;
    if (schema === null || typeof schema !== 'object' || Array.isArray(schema)) {
      throw new Error(`Unsupported schema node: ${JSON.stringify(schema)}`);
    }
    for (const key of Object.keys(schema)) {
      if (!KNOWN_KEYWORDS.has(key)) throw new Error(`Unsupported JSON Schema keyword: ${key}`);
    }

    const checks = [];
    const err = (msg) => `E(${p},${JSON.stringify(msg)},${s})`;

    if (schema.$ref !== undefined) {
      checks.push(`${defId(schema.$ref)}(${v},${p},${s})`);
    }
    if (schema.const !== undefined) {
      if (!isPrimitive(schema.const)) throw new Error(`Non-primitive const is unsupported: ${JSON.stringify(schema.const)}`);
      checks.push(`(${v}===${JSON.stringify(schema.const)}||${err('must be equal to constant')})`);
    }
    if (schema.enum !== undefined) {
      if (!Array.isArray(schema.enum) || !schema.enum.every(isPrimitive)) {
        throw new Error(`Non-primitive enum is unsupported: ${JSON.stringify(schema.enum)}`);
      }
      checks.push(`(${schema.enum.map((item) => `${v}===${JSON.stringify(item)}`).join('||')}||${err('must be equal to one of the allowed values')})`);
    }

    const hasStr = schema.minLength !== undefined || schema.maxLength !== undefined ||
      schema.pattern !== undefined || schema.format !== undefined;
    const hasNum = schema.minimum !== undefined || schema.exclusiveMinimum !== undefined ||
      schema.maximum !== undefined || schema.exclusiveMaximum !== undefined;
    const hasArr = schema.items !== undefined || schema.minItems !== undefined || schema.maxItems !== undefined;
    const hasObj = schema.properties !== undefined || schema.required !== undefined ||
      (schema.additionalProperties !== undefined && schema.additionalProperties !== true);

    if (schema.additionalProperties !== undefined && typeof schema.additionalProperties !== 'boolean' &&
      (schema.additionalProperties === null || typeof schema.additionalProperties !== 'object' || Array.isArray(schema.additionalProperties))) {
      throw new Error(`Unsupported additionalProperties schema: ${JSON.stringify(schema.additionalProperties)}`);
    }

    const emitStr = () => {
      const r = schema.pattern !== undefined ? regexId(schema.pattern) : '0';
      if (schema.format !== undefined && !(schema.format in FORMATS) && !AJV_FORMATS.has(schema.format)) {
        throw new Error(`Unsupported format: ${schema.format}`);
      }
      const f = schema.format !== undefined ? JSON.stringify(schema.format) : '0';
      return `S(${v},${p},${schema.minLength ?? 0},${schema.maxLength ?? -1},${r},${f},${s})`;
    };
    const emitNum = (isInt) => `N(${v},${p},${isInt},${schema.minimum ?? 'null'},${schema.exclusiveMinimum ?? 'null'},${schema.maximum ?? 'null'},${schema.exclusiveMaximum ?? 'null'},${s})`;
    const emitArr = () => {
      const itemFn = schema.items !== undefined ? `(x,q,z)=>${emit(schema.items, 'x', 'q', 'z')}` : '0';
      return `A(${v},${p},${schema.minItems ?? 0},${schema.maxItems ?? -1},${itemFn},${s})`;
    };
    const emitObj = () => {
      const req = schema.required?.length ? `[${schema.required.map((k) => JSON.stringify(k)).join(',')}]` : '0';
      const props = schema.properties
        ? `{${Object.entries(schema.properties).map(([k, ps]) => `${k === '__proto__' ? '["__proto__"]' : JSON.stringify(k)}:(x,q,z)=>${emit(ps, 'x', 'q', 'z')}`).join(',')}}`
        : '0';
      const extra = schema.additionalProperties === false
        ? '1'
        : schema.additionalProperties && typeof schema.additionalProperties === 'object'
          ? `(x,q,z)=>${emit(schema.additionalProperties, 'x', 'q', 'z')}`
          : '0';
      return `O(${v},${p},${req},${props},${extra},${s})`;
    };

    if (schema.type !== undefined) {
      if (schema.type === 'string') checks.push(hasStr ? emitStr() : `(typeof ${v}==="string"||${err('must be string')})`);
      else if (schema.type === 'integer') checks.push(hasNum ? emitNum(1) : `(isI(${v})||${err('must be integer')})`);
      else if (schema.type === 'number') checks.push(hasNum ? emitNum(0) : `((typeof ${v}==="number"&&isF(${v}))||${err('must be number')})`);
      else if (schema.type === 'boolean') checks.push(`(typeof ${v}==="boolean"||${err('must be boolean')})`);
      else if (schema.type === 'null') checks.push(`(${v}===null||${err('must be null')})`);
      else if (schema.type === 'array') checks.push(hasArr ? emitArr() : `(Array.isArray(${v})||${err('must be array')})`);
      else if (schema.type === 'object') checks.push(hasObj ? emitObj() : `(isObj(${v})||${err('must be object')})`);
      else throw new Error(`Unsupported JSON Schema type: ${JSON.stringify(schema.type)}`);
    } else {
      if (hasStr) checks.push(`(typeof ${v}!=="string"||${emitStr()})`);
      if (hasNum) checks.push(`(typeof ${v}!=="number"||!isF(${v})||${emitNum(0)})`);
      if (hasArr) checks.push(`(!Array.isArray(${v})||${emitArr()})`);
      if (hasObj) checks.push(`(!isObj(${v})||${emitObj()})`);
    }

    if (schema.anyOf !== undefined) {
      const nullIdx = schema.anyOf.findIndex((b) => b && typeof b === 'object' && b.type === 'null' && Object.keys(b).length === 1);
      if (schema.anyOf.length === 2 && nullIdx !== -1) {
        checks.push(`(${v}===null||${emit(schema.anyOf[1 - nullIdx], v, p, s)})`);
      } else {
        checks.push(`((${schema.anyOf.map((b) => emit(b, v, p, '1')).join('||')})||${err('must match a schema in anyOf')})`);
      }
    }
    if (schema.oneOf !== undefined) {
      checks.push(`((${schema.oneOf.map((b) => `(${emit(b, v, p, '1')}?1:0)`).join('+')})===1||${err('must match exactly one schema in oneOf')})`);
    }
    if (schema.allOf !== undefined) {
      for (const branch of schema.allOf) checks.push(emit(branch, v, p, s));
    }
    if (schema.if !== undefined) {
      const thenExpr = schema.then !== undefined ? emit(schema.then, v, p, s) : 'true';
      const elseExpr = schema.else !== undefined ? emit(schema.else, v, p, s) : 'true';
      checks.push(`(${emit(schema.if, v, p, '1')}?${thenExpr}:${elseExpr})`);
    } else if (schema.then !== undefined || schema.else !== undefined) {
      throw new Error('then/else without if is unsupported');
    }
    if (schema.not !== undefined) {
      checks.push(`(!${emit(schema.not, v, p, '1')}||${err('must NOT be valid')})`);
    }

    if (checks.length === 0) return 'true';
    return checks.length === 1 ? checks[0] : `(${checks.join('&&')})`;
  }

  const validatorLines = [];
  for (const [name, { schema, orderedTags }] of Object.entries(VALIDATORS)) {
    const body = emit(schemas[name], 'd', 'p', 's');
    const orderedHosts = 'unavailable_hosts' in (components[schema].properties ?? {});
    const listExprs = [];
    if (orderedTags) listExprs.push('v.notifications.map((row)=>row.tag)');
    if (orderedHosts) listExprs.push('v.unavailable_hosts');
    const orderedArg = listExprs.length > 0 ? `,(v)=>[${listExprs.join(',')}]` : '';
    validatorLines.push(`const V_${name}=(d,p,s)=>${body};`);
    validatorLines.push(`exports.${name}=wrap(V_${name}${orderedArg});`);
  }

  const defLines = [];
  for (let i = 0; i < defOrder.length; i += 1) {
    const name = defOrder[i];
    defLines.push(`const ${defIds.get(name)}=(d,p,s)=>${emit(schemas[name], 'd', 'p', 's')};`);
  }

  const regexLines = [...regexIds.entries()].map(
    ([pattern, id]) => `const ${id}=new RegExp(${JSON.stringify(pattern)},"u");`,
  );
  const formatEntries = [
    ...Object.entries(FORMATS).map(([name, re]) => `${JSON.stringify(name)}:(v)=>${re.toString()}.test(v)`),
    ...[...AJV_FORMATS].map((name) => `${JSON.stringify(name)}:fullFormats[${JSON.stringify(name)}].validate`),
  ];

  return [
    '// Generated by scripts/codegen/web-validators.mjs from ui/web/openapi.json — do not edit.',
    '"use strict";',
    'const uLen=require("ajv/dist/runtime/ucs2length").default;',
    'const fullFormats=require("ajv-formats/dist/formats").fullFormats;',
    'const hasOwn=Object.prototype.hasOwnProperty;',
    'const isObj=(d)=>d!==null&&typeof d==="object"&&!Array.isArray(d);',
    'const isI=Number.isInteger;',
    'const isF=Number.isFinite;',
    'let _e=null;',
    'const E=(p,m,s)=>s?false:((_e=[{instancePath:p,message:m}]),false);',
    `const F={${formatEntries.join(',')}};`,
    'function S(d,p,mn,mx,r,f,s){if(typeof d!=="string")return E(p,"must be string",s);if(mn>0||mx>=0){const l=uLen(d);if(mn>0&&l<mn)return E(p,`must NOT have fewer than ${mn} characters`,s);if(mx>=0&&l>mx)return E(p,`must NOT have more than ${mx} characters`,s);}if(r&&!r.test(d))return E(p,`must match pattern "${r.source}"`,s);if(f&&!F[f](d))return E(p,`must match format "${f}"`,s);return true;}',
    'function N(d,p,i,mn,xm,mx,xx,s){if(typeof d!=="number"||(i?!isI(d):!isF(d)))return E(p,i?"must be integer":"must be number",s);if(mn!==null&&d<mn)return E(p,`must be >= ${mn}`,s);if(xm!==null&&d<=xm)return E(p,`must be > ${xm}`,s);if(mx!==null&&d>mx)return E(p,`must be <= ${mx}`,s);if(xx!==null&&d>=xx)return E(p,`must be < ${xx}`,s);return true;}',
    'function A(d,p,mn,mx,fn,s){if(!Array.isArray(d))return E(p,"must be array",s);if(mn>0&&d.length<mn)return E(p,`must NOT have fewer than ${mn} items`,s);if(mx>=0&&d.length>mx)return E(p,`must NOT have more than ${mx} items`,s);if(fn){for(let i=0;i<d.length;i+=1){if(!fn(d[i],`${p}/${i}`,s))return false;}}return true;}',
    'function O(d,p,req,props,closed,s){if(!isObj(d))return E(p,"must be object",s);if(req){for(let i=0;i<req.length;i+=1){const k=req[i];if(!hasOwn.call(d,k)||d[k]===undefined)return E(p,`must have required property \'${k}\'`,s);}}if(props){for(const k in props){if(hasOwn.call(d,k)&&d[k]!==undefined){const q=`${p}/${k.replace(/~/g,"~0").replace(/\\//g,"~1")}`;if(!props[k](d[k],q,s))return false;}}}if(closed===1){for(const k in d){if(hasOwn.call(d,k)&&(!props||!hasOwn.call(props,k)))return E(p,`must NOT have additional properties \'${k}\'`,s);}}else if(closed){for(const k in d){if(hasOwn.call(d,k)&&(!props||!hasOwn.call(props,k))){const q=`${p}/${k.replace(/~/g,"~0").replace(/\\//g,"~1")}`;if(!closed(d[k],q,s))return false;}}}return true;}',
    'function meivaCompareCodePoints(left,right){const a=Array.from(left);const b=Array.from(right);const length=Math.min(a.length,b.length);for(let i=0;i<length;i+=1){const x=a[i].codePointAt(0);const y=b[i].codePointAt(0);if(x!==y)return x<y?-1:1;}return a.length===b.length?0:a.length<b.length?-1:1;}',
    'function wrap(fn,lists){function check(v){_e=null;const ok=fn(v,"",0);if(!ok){check.errors=_e;_e=null;return false;}if(lists){const all=lists(v);for(let j=0;j<all.length;j+=1){const vals=all[j];if(!vals)continue;for(let i=1;i<vals.length;i+=1){if(meivaCompareCodePoints(vals[i-1],vals[i])>=0){check.errors=[{instancePath:"",message:vals[i-1]===vals[i]?"must be unique":"must be sorted"}];return false;}}}}check.errors=null;return true;}check.errors=null;return check;}',
    ...regexLines,
    ...defLines,
    ...validatorLines,
    '',
  ].join('\n');
}

export function generateValidators(openapi) {
  const components = normalize(openapi.components.schemas);
  const closedComponents = normalize(openapi.components.schemas, true);
  const ajv = new Ajv2020({
    strict: true, allErrors: false, unicodeRegExp: true, formats: FORMATS,
  });
  addFormats(ajv, { mode: 'full', formats: [...AJV_FORMATS], keywords: false });
  const schemas = { ...components, ...Object.fromEntries(
    Object.entries(closedComponents).map(([name, schema]) => [`closed_${name}`, schema]),
  ) };
  for (const [name, { schema, rows, closed }] of Object.entries(VALIDATORS)) {
    schemas[name] = withRows((closed ? closedComponents : components)[schema], rows);
  }
  ajv.addSchema({ $id: 'meiva', $defs: schemas });
  // Compile once with Ajv2020 in strict mode so invalid refs, unknown formats, or
  // malformed schemas still fail codegen loudly without shipping Ajv's verbose output.
  for (const name of Object.keys(VALIDATORS)) {
    if (!ajv.getSchema(`meiva#/$defs/${name}`)) {
      throw new Error(`Ajv failed to compile validator schema: ${name}`);
    }
  }
  return compileValidators(schemas, components);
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
