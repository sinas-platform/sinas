// Overlays: an org adapts an agent a package installed without forking it.
// The overlay holds operations over the package's version (add/remove on the
// tool lists, text appended to the prompt, a model set, platform tools
// switched off, stricter approvals); the server writes the effective agent.
// Pure functions (tested in tests/overlays.test.mjs): the editor's draft and
// the operations it sends, the layers view, statuses, and server errors.

export type OverlayStatus = 'applied' | 'redundant' | 'conflict' | 'broken' | 'dormant' | 'suspended';

export interface OverlayTarget {
  kind: string;
  package: string;
  package_name: string;
  key: string;
}

export type OverlayOperations = Record<string, any>;

export interface Overlay {
  id: string;
  target: OverlayTarget;
  description: string | null;
  /** By canonical field name: {enabled_functions: {add, remove}, model: {set}, ...}. */
  operations: OverlayOperations;
  status: OverlayStatus;
  status_reason: string | null;
  checked_at: string;
  managed_by: string | null;
  config_name: string | null;
}

/** GET /overlays/target: what adapting a package's resource starts from. */
export interface OverlayTargetInfo {
  target: OverlayTarget;
  package_version: string | null;
  /** The package's values for the adaptable fields (canonical names). */
  base: Record<string, any> | null;
  /** The same fields as the agent has them now (overlay included). */
  effective: Record<string, any> | null;
  owned_by_package: boolean;
  /** Config names (camelCase): every adaptable field, and the locked ones. */
  adaptable: string[];
  locked: string[];
  overlay_id: string | null;
}

/** One overlay as a package preview or install checked it. */
export interface OverlayCheck {
  id: string;
  target: OverlayTarget;
  status: OverlayStatus;
  status_reason: string | null;
  /** "suspend": a broken overlay the install suspends (suspendBrokenOverlays). */
  action: string | null;
}

type OpKind = 'list' | 'append' | 'set' | 'remove' | 'approvals';

export interface OverlayField {
  /** Canonical (snake_case) name, as operations are keyed. */
  field: string;
  /** Config (camelCase) name, as locks and messages name it. */
  name: string;
  label: string;
  op: OpKind;
  /** For list entries that are objects: the key naming the resource. */
  entryKey?: string;
  /** The word server messages use for one entry ("function 'a/b'"). */
  noun?: string;
}

const toCamel = (field: string) => field.replace(/_([a-z])/g, (_, c: string) => c.toUpperCase());

const field = (f: string, label: string, op: OpKind, extra: Partial<OverlayField> = {}): OverlayField => ({
  field: f,
  name: toCamel(f),
  label,
  op,
  ...extra,
});

/** The whitelist, in the order the editor shows it. */
export const OVERLAY_FIELDS: OverlayField[] = [
  field('enabled_functions', 'Functions', 'list', { noun: 'function' }),
  field('enabled_connectors', 'Connectors', 'list', { entryKey: 'connector', noun: 'connector' }),
  field('enabled_queries', 'Queries', 'list', { noun: 'query' }),
  field('enabled_skills', 'Skills', 'list', { entryKey: 'skill', noun: 'skill' }),
  field('enabled_pipelines', 'Pipelines', 'list', { noun: 'pipeline' }),
  field('enabled_agents', 'Agents it can call', 'list', { noun: 'agent' }),
  field('enabled_mcp_servers', 'MCP servers', 'list', { entryKey: 'server', noun: 'MCP server' }),
  field('enabled_stores', 'Stores', 'list', { entryKey: 'store', noun: 'store' }),
  field('enabled_collections', 'Collections', 'list', { entryKey: 'collection', noun: 'collection' }),
  field('enabled_components', 'Components', 'list', { noun: 'component' }),
  field('system_prompt', 'Instructions', 'append'),
  field('llm_provider_name', 'LLM provider', 'set', { noun: 'LLM provider' }),
  field('model', 'Model', 'set'),
  field('temperature', 'Temperature', 'set'),
  field('max_tokens', 'Max tokens', 'set'),
  field('provider_overrides', 'Provider settings', 'set'),
  field('system_tools', 'Platform tools', 'remove'),
  field('tool_approvals', 'Approvals', 'approvals'),
];

export const LIST_FIELDS = OVERLAY_FIELDS.filter((f) => f.op === 'list');
export const SET_FIELDS = OVERLAY_FIELDS.filter((f) => f.op === 'set');
const BY_FIELD = new Map(OVERLAY_FIELDS.map((f) => [f.field, f]));

export function overlayField(name: string): OverlayField | undefined {
  return BY_FIELD.get(name) ?? OVERLAY_FIELDS.find((f) => f.name === name);
}

// ------------------------------------------------------------ locks

/** Why a field can't be adapted, or null when it can. `locked`: config names. */
export function lockedReason(name: string, locked: string[] | undefined, install: string): string | null {
  if (!locked?.includes(name)) return null;
  return `Package "${install}" doesn't let this be adapted.`;
}

/** Every adaptable field is locked (adaptable: false). */
export function allLocked(info: Pick<OverlayTargetInfo, 'adaptable' | 'locked'> | null | undefined): boolean {
  return !!info && info.adaptable.length > 0 && info.adaptable.every((n) => info.locked.includes(n));
}

// ------------------------------------------------------------ list entries

/** The reference a list entry names ("namespace/name"). */
export function refOf(fieldName: string, entry: any): string | null {
  if (typeof entry === 'string') return entry;
  const key = BY_FIELD.get(fieldName)?.entryKey;
  if (entry && typeof entry === 'object' && key && typeof entry[key] === 'string') return entry[key];
  return null;
}

/** One entry as the editor holds it. `detail`: connector operations or MCP
 * tool patterns, comma-separated (empty: all). `raw`: the stored object, so
 * keys the editor doesn't show (connector parameters) survive a save. */
export interface AddEntry {
  ref: string;
  detail: string;
  access: 'readonly' | 'readwrite';
  preload: boolean;
  raw?: Record<string, any>;
}

const splitNames = (text: string) =>
  text
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean);

export function newAddEntry(fieldName: string): AddEntry {
  // A bare store name means read-write (as in config); a collection read-only.
  return { ref: '', detail: '', access: fieldName === 'enabled_stores' ? 'readwrite' : 'readonly', preload: false };
}

export function addEntryFrom(fieldName: string, entry: any): AddEntry {
  const base = newAddEntry(fieldName);
  if (typeof entry === 'string') return { ...base, ref: entry };
  if (!entry || typeof entry !== 'object') return base;
  const detail =
    fieldName === 'enabled_connectors' ? entry.operations : fieldName === 'enabled_mcp_servers' ? entry.tools : null;
  return {
    ref: refOf(fieldName, entry) ?? '',
    detail: Array.isArray(detail) ? detail.join(', ') : '',
    access: entry.access === 'readwrite' ? 'readwrite' : entry.access === 'readonly' ? 'readonly' : base.access,
    preload: !!entry.preload,
    raw: entry,
  };
}

/** The entry as the API takes it (a reference, or an object for the kinds
 * whose entries carry settings). */
export function addEntryPayload(fieldName: string, entry: AddEntry): any {
  const ref = entry.ref.trim();
  const raw = entry.raw ?? {};
  switch (fieldName) {
    case 'enabled_connectors':
      return { ...raw, connector: ref, operations: splitNames(entry.detail) };
    case 'enabled_mcp_servers':
      return { ...raw, server: ref, tools: splitNames(entry.detail) };
    case 'enabled_skills':
      return { ...raw, skill: ref, preload: entry.preload };
    case 'enabled_stores':
      return { ...raw, store: ref, access: entry.access };
    case 'enabled_collections':
      return { ...raw, collection: ref, access: entry.access };
    default:
      return ref;
  }
}

// ------------------------------------------------------------ the editor's draft

export interface OverlayDraft {
  description: string;
  lists: Record<string, { add: AddEntry[]; remove: string[] }>;
  /** Text added after the package's prompt. */
  append: string;
  /** Per set field: whether the org sets it, and the value as typed
   * (empty: the platform default). */
  sets: Record<string, { on: boolean; value: string }>;
  /** Platform tools (system tools) switched off. */
  removeTools: string[];
  approvals: { askByDefault: boolean; rules: string[] };
}

export function emptyDraft(): OverlayDraft {
  return {
    description: '',
    lists: Object.fromEntries(LIST_FIELDS.map((f) => [f.field, { add: [], remove: [] }])),
    append: '',
    sets: Object.fromEntries(SET_FIELDS.map((f) => [f.field, { on: false, value: '' }])),
    removeTools: [],
    approvals: { askByDefault: false, rules: [] },
  };
}

const setText = (value: any): string => {
  if (value === null || value === undefined) return '';
  if (typeof value === 'object') return JSON.stringify(value, null, 2);
  return String(value);
};

export function draftFromOperations(ops: OverlayOperations | null | undefined, description?: string | null): OverlayDraft {
  const draft = emptyDraft();
  draft.description = description ?? '';
  for (const [name, op] of Object.entries(ops ?? {})) {
    if (!op) continue;
    const f = BY_FIELD.get(name);
    if (!f) continue;
    if (f.op === 'list') {
      draft.lists[name] = {
        add: (op.add ?? []).map((e: any) => addEntryFrom(name, e)),
        remove: [...(op.remove ?? [])],
      };
    } else if (f.op === 'append') {
      draft.append = op.append ?? '';
    } else if (f.op === 'set') {
      draft.sets[name] = { on: true, value: setText(op.set) };
    } else if (f.op === 'remove') {
      draft.removeTools = [...(op.remove ?? [])];
    } else if (f.op === 'approvals') {
      draft.approvals = {
        askByDefault: op.default === 'ask',
        rules: (op.rules ?? []).map((r: any) => (typeof r === 'string' ? r : r?.match ?? '')).filter(Boolean),
      };
    }
  }
  return draft;
}

function setValue(name: string, text: string): { value?: any; error?: string } {
  const t = text.trim();
  if (t === '') return { value: null };
  if (name === 'temperature') {
    const n = Number(t);
    if (!Number.isFinite(n) || n < 0 || n > 2) return { error: 'Temperature is a number from 0 to 2.' };
    return { value: n };
  }
  if (name === 'max_tokens') {
    const n = Number(t);
    if (!Number.isInteger(n) || n < 1) return { error: 'Max tokens is a whole number above 0.' };
    return { value: n };
  }
  if (name === 'provider_overrides') {
    try {
      const v = JSON.parse(t);
      if (!v || typeof v !== 'object' || Array.isArray(v)) return { error: 'Provider settings are a JSON object.' };
      return { value: v };
    } catch {
      return { error: 'Provider settings are a JSON object.' };
    }
  }
  return { value: t };
}

/** The operations the draft says, canonical, without empty ones; and what
 * is wrong with it, by config name. */
export function operationsFromDraft(draft: OverlayDraft): { operations: OverlayOperations; errors: Record<string, string> } {
  const operations: OverlayOperations = {};
  const errors: Record<string, string> = {};
  for (const f of LIST_FIELDS) {
    const list = draft.lists[f.field];
    if (!list) continue;
    const add = list.add.filter((e) => e.ref.trim()).map((e) => addEntryPayload(f.field, e));
    const remove = [...new Set(list.remove.map((r) => r.trim()).filter(Boolean))];
    if (add.length || remove.length) operations[f.field] = { add, remove };
  }
  if (draft.append.trim()) operations.system_prompt = { append: draft.append.trim() };
  for (const f of SET_FIELDS) {
    const s = draft.sets[f.field];
    if (!s?.on) continue;
    const { value, error } = setValue(f.field, s.value);
    if (error) errors[f.name] = error;
    else operations[f.field] = { set: value };
  }
  const tools = [...new Set(draft.removeTools.filter(Boolean))];
  if (tools.length) operations.system_tools = { remove: tools };
  const rules = draft.approvals.rules.map((r) => r.trim()).filter(Boolean);
  if (draft.approvals.askByDefault || rules.length) {
    operations.tool_approvals = {
      ...(draft.approvals.askByDefault ? { default: 'ask' } : {}),
      rules: rules.map((match) => ({ match, action: 'ask' })),
    };
  }
  return { operations, errors };
}

/** The fields the overlay still changes but the package now locks (an
 * update locked them after the overlay was written), by config name. The
 * server refuses a save that keeps them: remove them first (clearField). */
export function lockedInUse(operations: OverlayOperations, locked: string[] | undefined): string[] {
  if (!locked?.length) return [];
  return OVERLAY_FIELDS.filter((f) => f.field in operations && locked.includes(f.name)).map((f) => f.name);
}

/** The draft without the organization's change to one field (canonical or
 * config name): what the package says applies there again. */
export function clearField(draft: OverlayDraft, name: string): OverlayDraft {
  const f = overlayField(name);
  if (!f) return draft;
  switch (f.op) {
    case 'list':
      return { ...draft, lists: { ...draft.lists, [f.field]: { add: [], remove: [] } } };
    case 'append':
      return { ...draft, append: '' };
    case 'set':
      return { ...draft, sets: { ...draft.sets, [f.field]: { on: false, value: '' } } };
    case 'remove':
      return { ...draft, removeTools: [] };
    case 'approvals':
      return { ...draft, approvals: { askByDefault: false, rules: [] } };
  }
}

/** The body for POST /overlays (with a target) or PUT /overlays/{id}
 * (without: the whole overlay is replaced, so every operation is sent). */
export function overlayPayload(draft: OverlayDraft, operations: OverlayOperations, target?: OverlayTarget) {
  return {
    ...(target ? { target: { kind: target.kind, package: target.package, key: target.key } } : {}),
    description: draft.description.trim() || null,
    ...operations,
  };
}

// ------------------------------------------------------------ the layers view

/** A list entry in plain words: "ns/name", with its settings. */
export function entryText(fieldName: string, entry: any): string {
  const ref = refOf(fieldName, entry) ?? JSON.stringify(entry);
  if (!entry || typeof entry !== 'object') return ref;
  if (fieldName === 'enabled_connectors') {
    const ops: string[] = entry.operations ?? [];
    return ops.length ? `${ref} (${ops.join(', ')})` : `${ref} (all operations)`;
  }
  if (fieldName === 'enabled_mcp_servers') {
    const tools: string[] = entry.tools ?? [];
    return tools.length ? `${ref} (${tools.join(', ')})` : ref;
  }
  if (fieldName === 'enabled_skills') return entry.preload ? `${ref} (preloaded)` : ref;
  if (fieldName === 'enabled_stores' || fieldName === 'enabled_collections') {
    return entry.access === 'readwrite' ? `${ref} (read-write)` : `${ref} (read-only)`;
  }
  return ref;
}

const toolName = (t: any): string => (typeof t === 'string' ? t : t?.name ?? JSON.stringify(t));

/** A field's value in plain words. */
export function valueText(fieldName: string, value: any): string {
  const f = BY_FIELD.get(fieldName);
  if (!f) return value === null || value === undefined ? '' : JSON.stringify(value);
  if (f.op === 'list') {
    const list: any[] = value ?? [];
    return list.length ? list.map((e) => entryText(fieldName, e)).join('\n') : 'none';
  }
  if (f.op === 'remove') {
    const list: any[] = value ?? [];
    return list.length ? list.map(toolName).join(', ') : 'none';
  }
  if (f.op === 'approvals') {
    const v = value ?? {};
    const rules: any[] = v.rules ?? [];
    const head = `${v.default === 'ask' ? 'ask' : 'run'} by default`;
    return rules.length ? `${head}\n${rules.map((r) => `${r.match}: ${r.action}`).join('\n')}` : head;
  }
  if (value === null || value === undefined || value === '') {
    return f.op === 'append' ? 'none' : 'default';
  }
  if (typeof value === 'object') return JSON.stringify(value);
  return String(value);
}

/** An overlay operation in plain words, or null for none. */
export function operationText(fieldName: string, op: any): string | null {
  const f = BY_FIELD.get(fieldName);
  if (!f || !op) return null;
  if (f.op === 'list') {
    const parts: string[] = [];
    if (op.add?.length) parts.push(`add ${op.add.map((e: any) => entryText(fieldName, e)).join(', ')}`);
    if (op.remove?.length) parts.push(`remove ${op.remove.join(', ')}`);
    return parts.join('; ') || null;
  }
  if (f.op === 'append') return op.append ? `add after the package's: ${op.append}` : null;
  if (f.op === 'set') {
    const v = op.set;
    return v === null || v === undefined ? 'set to the default' : `set to ${typeof v === 'object' ? JSON.stringify(v) : v}`;
  }
  if (f.op === 'remove') return op.remove?.length ? `switch off ${op.remove.join(', ')}` : null;
  if (f.op === 'approvals') {
    const parts: string[] = [];
    if (op.default === 'ask') parts.push('ask by default');
    const rules: any[] = op.rules ?? [];
    if (rules.length) parts.push(`ask first for ${rules.map((r) => r.match).join(', ')}`);
    return parts.join('; ') || null;
  }
  return null;
}

export interface LayerRow {
  field: string;
  name: string;
  label: string;
  packageValue: string;
  overlay: string | null;
  effectiveValue: string;
  /** The effective value differs from the package's. */
  changed: boolean;
  locked: boolean;
}

const same = (a: any, b: any) => JSON.stringify(a ?? null) === JSON.stringify(b ?? null);
const isEmpty = (v: any) =>
  v === null || v === undefined || v === '' || (Array.isArray(v) && v.length === 0) ||
  (typeof v === 'object' && !Array.isArray(v) && Object.keys(v).length === 0);

/** Per adaptable field: the package's value, the overlay's operation and
 * the effective value. Fields nobody sets are left out. */
export function layerRows(
  info: Pick<OverlayTargetInfo, 'base' | 'effective' | 'locked'>,
  operations: OverlayOperations | null | undefined,
): LayerRow[] {
  const base = info.base ?? {};
  const effective = info.effective ?? {};
  const rows: LayerRow[] = [];
  for (const f of OVERLAY_FIELDS) {
    const op = operationText(f.field, operations?.[f.field]);
    const b = base[f.field];
    const e = effective[f.field];
    // The default temperature (0.7) is said by every agent: only shown when it moves.
    const quiet = f.field === 'temperature' && same(b, e) && !op;
    if (quiet || (!op && isEmpty(b) && isEmpty(e))) continue;
    rows.push({
      field: f.field,
      name: f.name,
      label: f.label,
      packageValue: info.base ? valueText(f.field, b) : 'not shipped',
      overlay: op,
      effectiveValue: info.effective ? valueText(f.field, e) : 'not installed',
      changed: !!info.base && !!info.effective && !same(b, e),
      locked: info.locked.includes(f.name),
    });
  }
  return rows;
}

// ------------------------------------------------------------ statuses

export type StatusTone = 'ok' | 'warn' | 'error' | 'muted';

const STATUS: Record<OverlayStatus, { label: string; tone: StatusTone; help: string }> = {
  applied: { label: 'Applied', tone: 'ok', help: 'The adaptation is in effect.' },
  redundant: {
    label: 'Redundant',
    tone: 'warn',
    help: 'In effect, but some changes do nothing now: the package already does them. You can remove them.',
  },
  conflict: {
    label: 'Conflict',
    tone: 'warn',
    help: 'A package update changed a value you set. Your value still wins. Shown until you change the adaptation or a later update finds no conflict.',
  },
  broken: {
    label: 'Broken',
    tone: 'error',
    help: "It can't apply as it is. Change it, or reset the agent to the package.",
  },
  dormant: {
    label: 'Dormant',
    tone: 'muted',
    help: "Not in effect: the package isn't installed, or the agent isn't the package's. It applies again once it is.",
  },
  suspended: {
    label: 'Suspended',
    tone: 'warn',
    help: 'Not in effect: a package update suspended it because it was broken. Save it again to resume it.',
  },
};

export function overlayStatusInfo(status: string | null | undefined): { label: string; tone: StatusTone; help: string } {
  return STATUS[status as OverlayStatus] ?? { label: status || 'Unknown', tone: 'muted', help: '' };
}

/** The overlays a package preview (or install) checked: the package's own
 * and those of the packages it installs first, each with its install name. */
export function previewOverlayChecks(preview: any): Array<OverlayCheck & { install: string }> {
  if (!preview) return [];
  const own: OverlayCheck[] = preview.overlays ?? [];
  const out = own.map((c) => ({ ...c, install: c.target?.package ?? preview.instance ?? '' }));
  for (const d of preview.dependencies ?? []) {
    for (const c of (d.overlays ?? []) as OverlayCheck[]) {
      out.push({ ...c, install: c.target?.package ?? d.install_name ?? '' });
    }
  }
  return out;
}

/** A broken overlay refuses the install unless the operator suspends it. */
export function hasBrokenOverlays(checks: OverlayCheck[]): boolean {
  return checks.some((c) => c.status === 'broken');
}

/** What an install preview is for, as the operator entered it: the package
 * (its pasted YAML or its repository), the install name, and the variable
 * values (its own and those of the packages it installs first). */
export interface InstallInputs {
  source: unknown;
  instance?: string;
  variables?: Record<string, any>;
  dependencyVariables?: Record<string, Record<string, any>>;
}

const canonical = (value: any): any =>
  Array.isArray(value)
    ? value.map(canonical)
    : value && typeof value === 'object'
      ? Object.keys(value).sort().map((k) => [k, canonical(value[k])])
      : value;

/** The inputs as one comparable key (key order doesn't count, a blank
 * install name is none). */
export function installInputsKey(inputs: InstallInputs): string {
  return JSON.stringify([
    canonical(inputs.source ?? null),
    (inputs.instance ?? '').trim(),
    canonical(inputs.variables ?? {}),
    canonical(inputs.dependencyVariables ?? {}),
  ]);
}

/** Whether the operator's opt-in to suspend broken adaptations still holds.
 * `givenFor`: the installInputsKey of the inputs it was given for (null:
 * not given). It covers exactly those inputs: another YAML, install name or
 * value withdraws it, so the next preview asks again. */
export function suspensionHolds(givenFor: string | null, inputs: InstallInputs): boolean {
  return givenFor !== null && givenFor === installInputsKey(inputs);
}

/** How an overlay fares in an install, in plain words. `installed`: said
 * after the install (it suspended), else before (it would). */
export function checkText(check: OverlayCheck, options: { installed?: boolean } = {}): string {
  const info = overlayStatusInfo(check.status);
  const verdict =
    check.action === 'suspend' ? (options.installed ? 'Broken, suspended' : 'Broken, will be suspended') : info.label;
  return check.status_reason ? `${verdict}: ${check.status_reason}` : verdict;
}

// ------------------------------------------------------------ server errors

/** What the server refused, split into messages that name a field (shown
 * next to it, by config name) and the rest. `detail`: the response's
 * detail (a message, or a validation error list). `targetKey`: the agent
 * being adapted, so its own name in a message isn't read as a reference. */
export function serverErrors(detail: any, targetKey?: string): { general: string[]; byField: Record<string, string[]> } {
  const byField: Record<string, string[]> = {};
  const general: string[] = [];
  const add = (name: string, msg: string) => {
    const list = (byField[name] ??= []);
    if (!list.includes(msg)) list.push(msg);
  };
  const messages: Array<{ msg: string; loc: string[] }> = [];
  if (typeof detail === 'string') messages.push({ msg: detail, loc: [] });
  else if (Array.isArray(detail)) {
    for (const e of detail) {
      const loc = Array.isArray(e?.loc) ? e.loc.filter((p: any) => p !== 'body').map(String) : [];
      const msg = typeof e?.msg === 'string' ? e.msg.replace(/^Value error, /, '') : JSON.stringify(e);
      messages.push({ msg: loc.length ? `${loc.join('.')}: ${msg}` : msg, loc });
    }
  } else if (detail) messages.push({ msg: typeof detail?.message === 'string' ? detail.message : JSON.stringify(detail), loc: [] });

  for (const { msg, loc } of messages) {
    const named = new Set<string>();
    const fromLoc = loc.length ? overlayField(loc[0]) : undefined;
    if (fromLoc) named.add(fromLoc.name);
    else {
      for (const f of OVERLAY_FIELDS) {
        // "model, systemPrompt be adapted", "enabledFunctions: ...", "add: ..."
        if (new RegExp(`\\b(${f.name}|${f.field})\\b`).test(msg)) named.add(f.name);
        if (f.noun) {
          const re = new RegExp(`(?:^|[\\s,(:])${f.noun} '([^']+)'`, 'g');
          for (const m of msg.matchAll(re)) {
            if (!(f.field === 'enabled_agents' && m[1] === targetKey)) named.add(f.name);
          }
        }
      }
    }
    if (named.size) for (const n of named) add(n, msg);
    else general.push(msg);
  }
  return { general, byField };
}
