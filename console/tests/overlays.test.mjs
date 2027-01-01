// Tests for console/src/lib/overlays.ts: adapting a package's agent with an
// overlay (the editor's draft and operations, the layers view, statuses,
// server errors).
//
// Run: npm test (node:test; the module is transpiled with esbuild).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';

const entry = fileURLToPath(new URL('../src/lib/overlays.ts', import.meta.url));
const { outputFiles } = await build({ entryPoints: [entry], bundle: true, format: 'esm', write: false, logLevel: 'silent' });
const m = await import(`data:text/javascript;base64,${Buffer.from(outputFiles[0].text).toString('base64')}`);

const OPS = {
  enabled_functions: { add: ['acme/lookup-contract'], remove: ['support/escalate-external'] },
  enabled_connectors: { add: [{ connector: 'acme/github', operations: ['get-pull', 'comment-on-issue'], parameters: { 'get-pull': { owner: 'acme' } } }], remove: [] },
  enabled_stores: { add: [{ store: 'acme/notes', access: 'readonly' }], remove: [] },
  system_prompt: { append: 'Answer in Dutch.' },
  model: { set: 'gpt-5.1' },
  llm_provider_name: { set: null },
  temperature: { set: 0.2 },
  provider_overrides: { set: { reasoning_effort: 'low' } },
  system_tools: { remove: ['codeExecution'] },
  tool_approvals: { default: 'ask', rules: [{ match: 'support__refund*', action: 'ask' }] },
};

test('the whitelist has every adaptable agent field, with config names', () => {
  const names = m.OVERLAY_FIELDS.map((f) => f.name);
  for (const n of ['enabledFunctions', 'enabledConnectors', 'enabledMcpServers', 'systemPrompt', 'llmProviderName',
    'maxTokens', 'providerOverrides', 'systemTools', 'toolApprovals']) {
    assert.ok(names.includes(n), n);
  }
  assert.equal(m.overlayField('enabled_mcp_servers').name, 'enabledMcpServers');
  assert.equal(m.overlayField('enabledMcpServers').field, 'enabled_mcp_servers');
  assert.equal(m.LIST_FIELDS.length, 10);
});

test('operations round-trip through the draft', () => {
  const draft = m.draftFromOperations(OPS, 'Ours');
  assert.equal(draft.description, 'Ours');
  assert.equal(draft.lists.enabled_connectors.add[0].detail, 'get-pull, comment-on-issue');
  assert.equal(draft.sets.model.value, 'gpt-5.1');
  assert.equal(draft.sets.llm_provider_name.on, true);
  assert.equal(draft.sets.llm_provider_name.value, '');
  assert.deepEqual(draft.approvals, { askByDefault: true, rules: ['support__refund*'] });
  const { operations, errors } = m.operationsFromDraft(draft);
  assert.deepEqual(errors, {});
  // The connector's parameters (not in the editor) survive the save.
  assert.deepEqual(operations, OPS);
});

test('an empty draft says nothing; blanks are dropped', () => {
  assert.deepEqual(m.operationsFromDraft(m.emptyDraft()).operations, {});
  const draft = m.emptyDraft();
  draft.lists.enabled_functions.add = [{ ...m.newAddEntry('enabled_functions'), ref: '  ' }];
  draft.lists.enabled_functions.remove = ['', 'a/b', 'a/b'];
  draft.approvals.rules = ['  '];
  draft.append = '   ';
  assert.deepEqual(m.operationsFromDraft(draft).operations, { enabled_functions: { add: [], remove: ['a/b'] } });
});

test('new entries take the settings of their kind', () => {
  const entry = (field, patch) => m.addEntryPayload(field, { ...m.newAddEntry(field), ...patch });
  assert.deepEqual(entry('enabled_connectors', { ref: 'acme/github' }), { connector: 'acme/github', operations: [] });
  assert.deepEqual(entry('enabled_mcp_servers', { ref: 'acme/mcp', detail: 'read_*, list' }), { server: 'acme/mcp', tools: ['read_*', 'list'] });
  assert.deepEqual(entry('enabled_stores', { ref: 'acme/s' }), { store: 'acme/s', access: 'readwrite' });
  assert.deepEqual(entry('enabled_collections', { ref: 'acme/c' }), { collection: 'acme/c', access: 'readonly' });
  assert.deepEqual(entry('enabled_skills', { ref: 'acme/k', preload: true }), { skill: 'acme/k', preload: true });
  assert.equal(entry('enabled_queries', { ref: ' acme/q ' }), 'acme/q');
});

test('set values are checked and typed', () => {
  const draft = m.emptyDraft();
  draft.sets.temperature = { on: true, value: 'hot' };
  draft.sets.max_tokens = { on: true, value: '1.5' };
  draft.sets.provider_overrides = { on: true, value: '[1]' };
  draft.sets.model = { on: false, value: 'ignored' };
  const { operations, errors } = m.operationsFromDraft(draft);
  assert.deepEqual(Object.keys(errors).sort(), ['maxTokens', 'providerOverrides', 'temperature']);
  assert.deepEqual(operations, {});
  draft.sets.temperature.value = '0';
  draft.sets.max_tokens.value = '';
  draft.sets.provider_overrides.value = '{"a": 1}';
  assert.deepEqual(m.operationsFromDraft(draft).operations, {
    temperature: { set: 0 }, max_tokens: { set: null }, provider_overrides: { set: { a: 1 } },
  });
});

test('the payload carries the target on create only', () => {
  const draft = m.draftFromOperations({ model: { set: 'x' } }, '');
  const ops = m.operationsFromDraft(draft).operations;
  const target = { kind: 'agents', package: 'support-desk', package_name: 'support-desk', key: 'support/triage' };
  assert.deepEqual(m.overlayPayload(draft, ops, target), {
    target: { kind: 'agents', package: 'support-desk', key: 'support/triage' }, description: null, model: { set: 'x' },
  });
  assert.deepEqual(m.overlayPayload(draft, ops), { description: null, model: { set: 'x' } });
});

test('locks name the package', () => {
  assert.equal(m.lockedReason('model', [], 'support-desk'), null);
  assert.match(m.lockedReason('model', ['model'], 'support-desk'), /support-desk/);
  assert.equal(m.allLocked({ adaptable: ['a', 'b'], locked: ['b', 'a'] }), true);
  assert.equal(m.allLocked({ adaptable: ['a', 'b'], locked: ['a'] }), false);
  assert.equal(m.allLocked(null), false);
});

test('layers: package value, operation, effective value per field', () => {
  const base = {
    enabled_functions: ['support/escalate-external', 'support/lookup'], enabled_connectors: [], model: null,
    temperature: 0.7, system_prompt: 'Triage tickets.', system_tools: ['codeExecution'],
    tool_approvals: { default: 'auto', rules: [] },
  };
  const effective = {
    ...base, enabled_functions: ['support/lookup', 'acme/lookup-contract'], model: 'gpt-5.1',
    system_prompt: 'Triage tickets.\n\n## Organization instructions\n\nAnswer in Dutch.', system_tools: [],
    tool_approvals: { default: 'ask', rules: [{ match: 'support__refund*', action: 'ask' }] },
  };
  const ops = {
    enabled_functions: OPS.enabled_functions, model: OPS.model, system_prompt: OPS.system_prompt,
    system_tools: OPS.system_tools, tool_approvals: OPS.tool_approvals,
  };
  const rows = m.layerRows({ base, effective, locked: ['systemPrompt'] }, ops);
  const by = Object.fromEntries(rows.map((r) => [r.name, r]));
  // Nobody sets connectors or temperature: left out.
  assert.deepEqual(rows.map((r) => r.name), ['enabledFunctions', 'systemPrompt', 'model', 'systemTools', 'toolApprovals']);
  assert.equal(by.enabledFunctions.packageValue, 'support/escalate-external\nsupport/lookup');
  assert.equal(by.enabledFunctions.overlay, 'add acme/lookup-contract; remove support/escalate-external');
  assert.equal(by.enabledFunctions.changed, true);
  assert.equal(by.model.packageValue, 'default');
  assert.equal(by.model.overlay, 'set to gpt-5.1');
  assert.equal(by.systemPrompt.locked, true);
  assert.equal(by.systemTools.overlay, 'switch off codeExecution');
  assert.equal(by.systemTools.effectiveValue, 'none');
  assert.equal(by.toolApprovals.effectiveValue, 'ask by default\nsupport__refund*: ask');
  assert.equal(by.toolApprovals.overlay, 'ask by default; ask first for support__refund*');
});

test('layers without the package or the agent', () => {
  const rows = m.layerRows({ base: null, effective: { model: 'x' }, locked: [] }, { model: { set: 'x' } });
  assert.equal(rows[0].packageValue, 'not shipped');
  assert.equal(rows[0].changed, false);
});

test('entries in plain words', () => {
  assert.equal(m.entryText('enabled_connectors', { connector: 'a/b', operations: [] }), 'a/b (all operations)');
  assert.equal(m.entryText('enabled_connectors', { connector: 'a/b', operations: ['x'] }), 'a/b (x)');
  assert.equal(m.entryText('enabled_stores', { store: 'a/s', access: 'readwrite' }), 'a/s (read-write)');
  assert.equal(m.entryText('enabled_skills', { skill: 'a/k', preload: true }), 'a/k (preloaded)');
  assert.equal(m.operationText('llm_provider_name', { set: null }), 'set to the default');
  assert.equal(m.operationText('enabled_functions', { add: [], remove: [] }), null);
});

test('every status has a label, a tone and help', () => {
  for (const s of ['applied', 'redundant', 'conflict', 'broken', 'dormant', 'suspended']) {
    const info = m.overlayStatusInfo(s);
    assert.ok(info.label && info.help && info.tone, s);
  }
  assert.equal(m.overlayStatusInfo('broken').tone, 'error');
  assert.equal(m.overlayStatusInfo('whatever').label, 'whatever');
});

test('preview overlays: the package\'s and its dependencies\', and whether one is broken', () => {
  const check = (pkg, status, action = null) => ({
    id: `${pkg}-${status}`, target: { kind: 'agents', package: pkg, package_name: pkg, key: 'support/triage' },
    status, status_reason: status === 'applied' ? null : 'why', action,
  });
  const preview = {
    instance: 'support-desk',
    overlays: [check('support-desk', 'conflict')],
    dependencies: [{ install_name: 'base-kit', overlays: [check('base-kit', 'broken')] }, { install_name: 'x' }],
  };
  const checks = m.previewOverlayChecks(preview);
  assert.deepEqual(checks.map((c) => [c.install, c.status]), [['support-desk', 'conflict'], ['base-kit', 'broken']]);
  assert.equal(m.hasBrokenOverlays(checks), true);
  assert.equal(m.hasBrokenOverlays([check('a', 'applied')]), false);
  assert.deepEqual(m.previewOverlayChecks(null), []);
  assert.equal(m.checkText(check('a', 'broken', 'suspend')), 'Broken, will be suspended: why');
  assert.equal(m.checkText(check('a', 'applied')), 'Applied');
  assert.equal(m.checkText(check('a', 'broken', 'suspend'), { installed: true }), 'Broken, suspended: why');
});

test('server errors land on the fields they name', () => {
  const locked = m.serverErrors("overlay: the package doesn't let model, systemPrompt be adapted on agent 'support/triage'", 'support/triage');
  assert.deepEqual(Object.keys(locked.byField).sort(), ['model', 'systemPrompt']);
  assert.deepEqual(locked.general, []);

  const missing = m.serverErrors(
    "Agent 'support/triage' refers to things that don't exist (create them first, then add them to the agent): function 'acme/nope', connector 'acme/gone'",
    'support/triage',
  );
  assert.deepEqual(Object.keys(missing.byField).sort(), ['enabledConnectors', 'enabledFunctions']);

  const provider = m.serverErrors("LLM provider 'eu-gateway' not found");
  assert.deepEqual(Object.keys(provider.byField), ['llmProviderName']);

  const validation = m.serverErrors([
    { loc: ['body', 'tool_approvals', 'default'], msg: "Value error, default can only be tightened to 'ask'" },
    { loc: [], msg: 'Value error, not adaptable by an overlay: hooks' },
  ]);
  assert.deepEqual(Object.keys(validation.byField), ['toolApprovals']);
  assert.match(validation.byField.toolApprovals[0], /^tool_approvals\.default: default can only/);
  assert.deepEqual(validation.general, ['not adaptable by an overlay: hooks']);

  // The adapted agent's own name isn't a reference.
  const own = m.serverErrors("the adapted agent 'support/triage' isn't valid: spec: boom", 'support/triage');
  assert.deepEqual(own.byField, {});
  assert.equal(own.general.length, 1);
});

test('a field the package locked later: found, and removable on its own', () => {
  const draft = m.draftFromOperations(OPS, 'Ours');
  const { operations } = m.operationsFromDraft(draft);
  assert.deepEqual(m.lockedInUse(operations, ['model', 'systemPrompt', 'maxTokens']), ['systemPrompt', 'model']);
  assert.deepEqual(m.lockedInUse(operations, []), []);
  assert.deepEqual(m.lockedInUse(operations, undefined), []);

  let cleared = m.clearField(draft, 'model');
  cleared = m.clearField(cleared, 'system_prompt');
  const after = m.operationsFromDraft(cleared).operations;
  assert.equal(after.model, undefined);
  assert.equal(after.system_prompt, undefined);
  assert.deepEqual(m.lockedInUse(after, ['model', 'systemPrompt', 'maxTokens']), []);
  // Everything else stays as it was.
  const { model, system_prompt, ...rest } = operations;
  assert.deepEqual(after, rest);
  assert.equal(cleared.description, 'Ours');

  // Each kind of field clears.
  for (const name of ['enabledConnectors', 'systemTools', 'toolApprovals', 'temperature']) {
    const field = m.overlayField(name).field;
    assert.ok(field in operations, name);
    assert.equal(field in m.operationsFromDraft(m.clearField(draft, name)).operations, false, name);
  }
  assert.equal(m.clearField(draft, 'nope'), draft);
});

test('the opt-in to suspend broken adaptations holds only for the inputs it was given with', () => {
  const inputs = {
    source: { source: 'package:\n  name: support\n' },
    instance: 'support',
    variables: { REGION: 'eu', TOKEN: 's3cret' },
    dependencyVariables: { github: { GITHUB_TOKEN: 't' } },
  };
  const given = m.installInputsKey(inputs);
  assert.equal(m.suspensionHolds(null, inputs), false);
  assert.equal(m.suspensionHolds(given, inputs), true);
  // The same inputs: key order and the install name's spacing don't count.
  assert.equal(m.suspensionHolds(given, {
    dependencyVariables: { github: { GITHUB_TOKEN: 't' } },
    variables: { TOKEN: 's3cret', REGION: 'eu' },
    instance: ' support ',
    source: { source: 'package:\n  name: support\n' },
  }), true);
  // Any other input withdraws it.
  for (const changed of [
    { ...inputs, source: { source: 'package:\n  name: support\n  version: 2.0.0\n' } },
    { ...inputs, source: { repository: 'acme', package: 'support' } },
    { ...inputs, instance: 'support-eu' },
    { ...inputs, instance: '' },
    { ...inputs, variables: { REGION: 'us', TOKEN: 's3cret' } },
    { ...inputs, variables: { REGION: 'eu' } },
    { ...inputs, variables: { REGION: 'eu', TOKEN: 's3cret', EXTRA: '' } },
    { ...inputs, dependencyVariables: { github: { GITHUB_TOKEN: 'other' } } },
    { ...inputs, dependencyVariables: {} },
  ]) {
    assert.equal(m.suspensionHolds(given, changed), false, JSON.stringify(changed));
  }
});
