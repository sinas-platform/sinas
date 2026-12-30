// Tests for console/src/components/pipeline-steps/model.ts — the step input
// conversions (fields ⇄ JMESPath expression ⇄ literal text) must never change
// what a step receives. Expected expressions here were checked against the
// backend's resolver (app/services/pipeline_mapping.py, python jmespath):
// each expression and its fields form resolve to the same value.
//
// Run: npm test (node:test; model.ts is transpiled with esbuild, which vite
// already ships, so no extra dependency).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';

const entry = fileURLToPath(new URL('../src/components/pipeline-steps/model.ts', import.meta.url));
const { outputFiles } = await build({ entryPoints: [entry], bundle: true, format: 'esm', write: false, logLevel: 'silent' });
const m = await import(`data:text/javascript;base64,${Buffer.from(outputFiles[0].text).toString('base64')}`);

const INFO_FLOW = '{version: steps.fetch.output.body.version, auth_mode: steps.fetch.output.body.auth_mode, fail: input.fail}';

test('expression -> fields -> expression round-trips a multiselect hash exactly', () => {
  const input = m.expressionToInput(INFO_FLOW);
  assert.deepEqual(input, {
    'version.$': 'steps.fetch.output.body.version',
    'auth_mode.$': 'steps.fetch.output.body.auth_mode',
    'fail.$': 'input.fail',
  });
  assert.equal(m.inputToExpression(input), INFO_FLOW);
});

test('hash values: literals become literal fields, everything else stays an expression', () => {
  const expr = "{a: `1`, b: 'hi', c: `{\"x\": [1,2]}`, \"d-e\": foo[?a == 'x,y'].b, f: `\"str\"`, g: a || b, h: {n: x, m: y}}";
  const input = m.expressionToInput(expr);
  assert.deepEqual(input, {
    a: 1,
    b: 'hi',
    c: { x: [1, 2] },
    'd-e.$': "foo[?a == 'x,y'].b",
    f: 'str',
    'g.$': 'a || b',
    'h.$': '{n: x, m: y}',
  });
  assert.deepEqual(m.expressionToInput(m.inputToExpression(input)), input);
});

test('a JMESPath literal holding `.$` keys stays an expression (a fields literal would be evaluated)', () => {
  assert.deepEqual(m.expressionToInput('{a: `{"k.$": "x"}`}'), { 'a.$': '`{"k.$": "x"}`' });
});

test('expressions that are not a top-level hash are refused, not mangled', () => {
  for (const expr of [
    'steps.fetch.output.body',
    '{a: x}.a',
    '{a: x} | b',
    '[{version: steps.enrich.output.version}]',
    '`[1, 2]`',
    "'text'",
    '{a: }',
    '{a: x',
    '{"x.$": \'hi\'}', // as a fields key, `x.$` would become an expression key
    '{a: x, a: y}',
  ]) {
    assert.equal(m.expressionToInput(expr), null, expr);
  }
});

test('a literal-only object converts to a hash that splits back into fields', () => {
  const input = { a: 1, b: 'x', 'c d': [1, 'y'], e: { k: null } };
  const expr = m.inputToExpression(input);
  assert.equal(expr, "{a: `1`, b: 'x', \"c d\": `[1,\"y\"]`, e: `{\"k\":null}`}");
  assert.deepEqual(m.expressionToInput(expr), input);
});

test('an empty input is the literal `{}` (the backend rejects an empty expression)', () => {
  assert.equal(m.inputToExpression({}), '`{}`');
  assert.equal(m.inputToExpression(undefined), '`{}`');
  assert.deepEqual(m.expressionToInput('`{}`'), {});
  assert.deepEqual(m.expressionToInput(''), {});
  assert.deepEqual(m.expressionToInput('`{"a": 1}`'), { a: 1 });
});

test('nested templates convert to nested hashes', () => {
  const input = { nested: { 'k.$': 'input.fail', lit: [1, 'x'] }, 'e.$': 'run.id', q: "it's" };
  assert.equal(m.inputToExpression(input), "{nested: {k: input.fail, lit: `[1,\"x\"]`}, e: run.id, q: `\"it's\"`}");
});

test('literal text round-trips every value type', () => {
  for (const value of ['hello', '42', 'true', 'null', '=x', '', ' 42', '{"a":1}', 42, 1.5, true, false, null, { a: 1 }, [1, 'x']]) {
    assert.deepEqual(m.parseLiteral(m.literalText(value)), value, JSON.stringify(value));
  }
  assert.equal(m.literalText('42'), '=42');
  assert.equal(m.literalText('hello'), 'hello');
});

test('fields rows round-trip an object input', () => {
  const input = { userId: 'me', n: 42, s: '42', 'x.$': 'input.x', obj: { 'k.$': 'run.id' } };
  assert.deepEqual(m.rowsToInput(m.inputToRows(input)), input);
  assert.equal(m.literalTypeHint(m.inputToRows(input)[4].value), 'template');
});

test('rowsToInput keeps keys as typed, skips blank rows, last duplicate wins', () => {
  const rows = [
    { key: ' name ', value: 'Alice', kind: 'literal' },
    { key: '', value: 'pending', kind: 'literal' },
    { key: '   ', value: 'x', kind: 'expr' },
    { key: 'count', value: '1', kind: 'literal' },
    { key: 'count', value: 'input.n', kind: 'expr' },
  ];
  assert.deepEqual(m.rowsToInput(rows), { ' name ': 'Alice', 'count.$': 'input.n' });
  assert.deepEqual(m.duplicateRowKeys(rows), ['count']);
});

test('input mode is derived from the shape', () => {
  assert.equal(m.deriveInputMode({ name: 'a', type: 'function', 'input.$': 'x' }), 'expression');
  assert.equal(m.deriveInputMode({ name: 'a', type: 'function', input: { a: { b: 1 } } }), 'fields');
  assert.equal(m.deriveInputMode({ name: 'a', type: 'function', input: [1] }), 'json');
  assert.equal(m.deriveInputMode({ name: 'a', type: 'function' }), 'fields');
});

test('schema helpers tolerate boolean subschemas and fill defaults', () => {
  const schema = {
    type: 'object',
    properties: { anything: true, n: { type: 'integer' }, mode: { enum: ['a', 'b'] }, flag: { type: 'boolean', default: true } },
    required: ['n'],
  };
  assert.deepEqual(m.exampleInput(schema), { anything: '', n: 0, mode: 'a', flag: true });
  assert.deepEqual(m.inputSchemaFields(schema).map((f) => [f.name, f.required]), [
    ['anything', false], ['n', true], ['mode', false], ['flag', false],
  ]);
});

test('expression suggestions list run input fields and earlier steps only', () => {
  const steps = [
    { name: 'fetch', type: 'connector' },
    { name: 'enrich', type: 'function' },
    { name: 'store', type: 'load' },
  ];
  const at = (i) => m.expressionSuggestions(steps, i, { properties: { fail: {}, 'odd key': {} } });
  assert.deepEqual(at(0).map((g) => g.label), ['Run input', 'Cursor & run']);
  assert.deepEqual(at(0)[0].options, ['input', 'input.fail', 'input."odd key"']);
  assert.deepEqual(at(2)[1].options, ['steps.fetch.output', 'steps.fetch.output.body', 'steps.fetch.output.statusCode', 'steps.enrich.output']);
});

test('a mode-switch stash follows renames, survives reorders, and dies with its step', () => {
  // Rename: same count, stashed name gone, this position shows a new name.
  assert.equal(m.stashFate('fetch', 'fetch2', ['fetch2', 'store'], false), 'carry');
  // Reorder: the stashed step moved elsewhere — keep it (inactive here).
  assert.equal(m.stashFate('fetch', 'store', ['store', 'fetch'], false), 'keep');
  // Unchanged.
  assert.equal(m.stashFate('fetch', 'fetch', ['fetch', 'store'], false), 'keep');
  // Delete: the next step moved into this position; it must not inherit.
  assert.equal(m.stashFate('fetch', 'store', ['store'], true), 'clear');
  // Deleting another step leaves this one's stash alone.
  assert.equal(m.stashFate('fetch', 'fetch', ['fetch'], true), 'keep');
});

// --- forEach (run a connector/function step once per item) ---

const MAIL = {
  name: 'messages',
  type: 'connector',
  connector: 'mail/mail-api',
  operation: 'get-message',
  forEach: {
    'items.$': 'steps.history.output.body.history[].messagesAdded[].message.id',
    maxItems: 200,
    concurrency: 5,
    distinct: true,
    onItemError: 'skip',
  },
  input: { 'id.$': 'item', format: 'full' },
  retry: { maxAttempts: 3, backoff: 'exponential' },
};

test('forEach is a modeled key on connector and function steps only', () => {
  assert.deepEqual(m.extraKeys(MAIL), []);
  assert.deepEqual(m.extraKeys({ name: 'f', type: 'function', function: 'a/b', forEach: {} }), []);
  // Elsewhere the backend refuses it, so the form shows it as a raw key.
  assert.deepEqual(m.extraKeys({ name: 'a', type: 'agent', agent: 'a/b', forEach: {} }), ['forEach']);
  assert.equal(m.isForEach(MAIL), true);
  assert.equal(m.isForEach({ name: 'a', type: 'agent', forEach: {} }), false);
  assert.equal(m.isForEach({ name: 'x', type: 'connector' }), false);
});

test('readForEach shows every option and lists unknown forEach keys', () => {
  assert.deepEqual(m.readForEach(MAIL), {
    items: MAIL.forEach['items.$'],
    maxItems: '200',
    concurrency: '5',
    distinct: true,
    onItemError: 'skip',
    extra: [],
  });
  const odd = { ...MAIL, forEach: { 'items.$': 'x', maxItems: 'lots', future: 1 } };
  // Text that isn't a number yet shows as typed (validation flags it).
  assert.deepEqual(m.readForEach(odd), {
    items: 'x', maxItems: 'lots', concurrency: '', distinct: false, onItemError: 'fail', extra: ['future'],
  });
  assert.equal(m.readForEach({ ...MAIL, forEach: { maxItems: true } }).maxItems, '');
  assert.equal(m.readForEach({ ...MAIL, forEach: 'nope' }).items, '');
});

test('setForEachOption changes one key and keeps the rest in order', () => {
  const steps = [{ ...MAIL, forEach: { ...MAIL.forEach, future: { a: 1 } } }];
  const out = m.setForEachOption(steps, 0, 'maxItems', 50);
  assert.deepEqual(Object.keys(out[0].forEach), ['items.$', 'maxItems', 'concurrency', 'distinct', 'onItemError', 'future']);
  assert.equal(out[0].forEach.maxItems, 50);
  assert.deepEqual(out[0].forEach.future, { a: 1 });
  // Step-level keys and their order are untouched; the input is not mutated.
  assert.deepEqual(Object.keys(out[0]), Object.keys(steps[0]));
  assert.equal(steps[0].forEach.maxItems, 200);
  // undefined and defaults remove the key.
  const cleared = m.setForEachOption(m.setForEachOption(m.setForEachOption(steps, 0, 'concurrency', undefined),
    0, 'distinct', false), 0, 'onItemError', 'fail');
  assert.deepEqual(Object.keys(cleared[0].forEach), ['items.$', 'maxItems', 'future']);
});

test('the form leaves an untouched forEach step exactly as it was', () => {
  // Re-setting each option to the value it already has is a no-op on the JSON.
  let steps = [MAIL];
  const v = m.readForEach(MAIL);
  steps = m.setForEachOption(steps, 0, 'items.$', v.items);
  steps = m.setForEachOption(steps, 0, 'maxItems', m.countFromText(v.maxItems));
  steps = m.setForEachOption(steps, 0, 'concurrency', m.countFromText(v.concurrency));
  steps = m.setForEachOption(steps, 0, 'distinct', v.distinct);
  steps = m.setForEachOption(steps, 0, 'onItemError', v.onItemError);
  assert.equal(JSON.stringify(steps[0]), JSON.stringify(MAIL));
});

test('parseCount reads whole numbers only', () => {
  assert.equal(m.parseCount('200'), 200);
  assert.equal(m.parseCount(' 7 '), 7);
  assert.equal(m.parseCount('0'), 0);
  for (const t of ['', '1.5', '-3', 'abc', '1e3']) assert.equal(m.parseCount(t), undefined, t);
});

test('a wrong count entry stays on the step and blocks it; only an empty field clears it', () => {
  assert.equal(m.countFromText('12'), 12);
  assert.equal(m.countFromText(' 3 '), 3);
  assert.equal(m.countFromText(''), undefined);
  assert.equal(m.countFromText('  '), undefined);
  for (const t of ['1.5', '-', '-3', 'abc', '1e3']) assert.equal(m.countFromText(t), t, t);
  assert.equal(m.isCountText('2'), true);
  for (const t of ['', '0', '1.5', 'x']) assert.equal(m.isCountText(t), false, t);

  // Typing 1.5 over concurrency 5 keeps the key (as the typed text), the
  // field shows it, and both counts are refused until they're whole numbers.
  let steps = m.setForEachOption([MAIL], 0, 'concurrency', m.countFromText('1.5'));
  assert.equal(steps[0].forEach.concurrency, '1.5');
  assert.equal(m.readForEach(steps[0]).concurrency, '1.5');
  steps = m.setForEachOption(steps, 0, 'maxItems', m.countFromText('2.'));
  assert.deepEqual(m.validateSteps(steps).map((i) => i.message), [
    'Maximum items must be a whole number of at least 1',
    'Items at a time must be a whole number of at least 1',
  ]);
  // Corrected, they're numbers again; emptying concurrency means the default.
  steps = m.setForEachOption(steps, 0, 'maxItems', m.countFromText('20'));
  steps = m.setForEachOption(steps, 0, 'concurrency', m.countFromText(''));
  assert.deepEqual(m.validateSteps(steps), []);
  assert.equal(steps[0].forEach.maxItems, 20);
  assert.ok(!('concurrency' in steps[0].forEach));
});

test('toggleForEach adds a starter, restores what was turned off, and refuses a cursor step', () => {
  const plain = [{ name: 'get', type: 'function', function: 'a/b', input: {} }];
  const on = m.toggleForEach(plain, 0, true);
  assert.deepEqual(on[0].forEach, { 'items.$': '', maxItems: m.DEFAULT_MAX_ITEMS });
  assert.equal(JSON.stringify(m.toggleForEach(on, 0, false)), JSON.stringify(plain));
  const withCursor = [{ ...plain[0], cursor: { param: 'p', path: 'x' } }];
  assert.equal(m.toggleForEach(withCursor, 0, true), withCursor);
  // Turning it back on restores it before the input, the rest in order.
  const off = m.toggleForEach([MAIL], 0, false);
  assert.ok(!('forEach' in off[0]));
  assert.equal(JSON.stringify(off[0]), JSON.stringify(Object.fromEntries(Object.entries(MAIL).filter(([k]) => k !== 'forEach'))));
  const back = m.toggleForEach(off, 0, true);
  assert.equal(JSON.stringify(back[0]), JSON.stringify(MAIL));
  // Used up: off/on again with nothing remembered in between still works.
  assert.equal(JSON.stringify(m.toggleForEach(m.toggleForEach(back, 0, false), 0, true)[0]), JSON.stringify(MAIL));
  assert.deepEqual(Object.keys(m.toggleForEach([{ name: 'n', type: 'connector', retry: {} }], 0, true)[0]),
    ['name', 'type', 'retry', 'forEach']);
  const agent = [{ name: 'a', type: 'agent', agent: 'a/b' }];
  assert.equal(m.toggleForEach(agent, 0, true), agent);
});

test('a turned-off forEach stays with its step through edits and moves, not with its name or position', () => {
  const other = { name: 'store', type: 'load', connection: 'c', table: 't', 'items.$': 'x', 'primaryKey.$': 'item.id' };
  let steps = m.toggleForEach([MAIL, other], 0, false);
  // Edits elsewhere on the step, on another step, and a move keep it.
  steps = m.updateStep(steps, 0, { operation: 'get-thread' });
  steps = m.setStepKey(steps, 0, 'retry', undefined);
  steps = m.updateStep(steps, 1, { table: 't2' });
  steps = m.moveStep(steps, 0, 1);
  assert.equal(steps[1].name, 'messages');
  steps = m.toggleForEach(steps, 1, true);
  assert.deepEqual(steps[1].forEach, MAIL.forEach);
  // The step at its old position never inherits it.
  assert.equal(m.toggleForEach([{ name: 'n', type: 'connector', input: {} }], 0, true)[0].forEach.maxItems, m.DEFAULT_MAX_ITEMS);
  // It never reaches the saved JSON, and a copy doesn't carry it.
  const off = m.toggleForEach([MAIL], 0, false);
  assert.ok(!JSON.stringify(off).includes('history'));
  const dup = m.duplicateStep(off, 0);
  assert.equal(m.toggleForEach(dup, 1, true)[1].forEach.maxItems, m.DEFAULT_MAX_ITEMS);
  // Deleted and replaced by a new step with the same name: starts fresh.
  const replaced = [...m.removeStep(off, 0), { name: 'messages', type: 'connector', input: {} }];
  assert.equal(m.toggleForEach(replaced, 0, true)[0].forEach.maxItems, m.DEFAULT_MAX_ITEMS);
  // Same for a type change or a JSON edit (both replace the step).
  const retyped = m.replaceStep(off, 0, { ...m.newStep('function', []), name: 'messages' });
  assert.equal(m.toggleForEach(retyped, 0, true)[0].forEach.maxItems, m.DEFAULT_MAX_ITEMS);
  const edited = m.replaceStep(off, 0, JSON.parse(JSON.stringify(off[0])));
  assert.equal(m.toggleForEach(edited, 0, true)[0].forEach.maxItems, m.DEFAULT_MAX_ITEMS);
});

test('validateSteps checks the forEach options the backend requires', () => {
  const msgs = (step) => m.validateSteps([step]).map((i) => i.message);
  assert.deepEqual(msgs(MAIL), []);
  assert.deepEqual(msgs({ ...MAIL, forEach: { 'items.$': ' ', maxItems: 0, concurrency: 2.5, onItemError: 'retry' } }), [
    'Choose the list to go through',
    'Maximum items must be a whole number of at least 1',
    'Items at a time must be a whole number of at least 1',
    "If an item fails must be 'fail' or 'skip'",
  ]);
  assert.deepEqual(msgs({ ...MAIL, forEach: {} }).length, 2);
  assert.match(msgs({ ...MAIL, cursor: { param: 'p', path: 'x' } })[0], /can’t have a cursor/);
});

test('suggestions offer item/index inside a forEach input, and list per-item results after it', () => {
  const steps = [
    { name: 'history', type: 'connector', connector: 'mail/mail-api', operation: 'list' },
    MAIL,
    { name: 'transform', type: 'function', function: 'a/b', forEach: { 'items.$': 'x', maxItems: 5 } },
    { name: 'ingest', type: 'connector', connector: 'd/i', operation: 'ingest' },
  ];
  const at1 = m.expressionSuggestions(steps, 1);
  assert.deepEqual(at1[0], { label: 'Current item', options: ['item', 'index'] });
  // The list itself is read before any item exists.
  assert.ok(!m.expressionSuggestions(steps, 1, undefined, false).some((g) => g.label === 'Current item'));
  assert.ok(!m.expressionSuggestions(steps, 3).some((g) => g.label === 'Current item'));
  const earlier = m.expressionSuggestions(steps, 3).find((g) => g.label === 'Earlier steps').options;
  assert.deepEqual(earlier, [
    'steps.history.output', 'steps.history.output.body', 'steps.history.output.statusCode',
    'steps.messages.output', 'steps.messages.output[].body', 'steps.messages.output[].statusCode', 'steps.messages.output[].index',
    'steps.transform.output', 'steps.transform.output[].output', 'steps.transform.output[].index',
  ]);
});

test('references to a step whose name is not a plain identifier are quoted', () => {
  // Step names may contain '-'; bare, `steps.get-messages` is invalid JMESPath.
  // The quoted form was checked against the backend's python jmespath.
  assert.equal(m.stepOutputPath('fetch_2'), 'steps.fetch_2.output');
  assert.equal(m.stepOutputPath('get-messages'), 'steps."get-messages".output');
  const steps = [
    { name: 'get-messages', type: 'connector', connector: 'mail/mail-api', operation: 'get', forEach: { 'items.$': 'x', maxItems: 5 } },
    { name: 'list-ids', type: 'function', function: 'a/b' },
    { name: 'store', type: 'connector', connector: 'd/i', operation: 'ingest' },
  ];
  const earlier = m.expressionSuggestions(steps, 2).find((g) => g.label === 'Earlier steps').options;
  assert.deepEqual(earlier, [
    'steps."get-messages".output', 'steps."get-messages".output[].body',
    'steps."get-messages".output[].statusCode', 'steps."get-messages".output[].index',
    'steps."list-ids".output',
  ]);
  // The list picker (no current item) builds them the same way.
  const list = m.expressionSuggestions(steps, 2, undefined, false).find((g) => g.label === 'Earlier steps').options;
  assert.deepEqual(list, earlier);
});

test('a collapsed forEach step says it runs per item', () => {
  assert.equal(m.stepSummary(MAIL), 'mail/mail-api · get-message · per item');
  assert.equal(m.stepSummary({ name: 'f', type: 'function', function: 'a/b' }), 'a/b');
});
