// Tests for console/src/lib/packageOwnership.ts: package-owned resources are
// read-only in the console, and can be detached.
//
// Run: npm test (node:test; the module is transpiled with esbuild).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';

const entry = fileURLToPath(new URL('../src/lib/packageOwnership.ts', import.meta.url));
const { outputFiles } = await build({ entryPoints: [entry], bundle: true, format: 'esm', write: false, logLevel: 'silent' });
const m = await import(`data:text/javascript;base64,${Buffer.from(outputFiles[0].text).toString('base64')}`);

test('only a package manager owns a row', () => {
  assert.equal(m.packageOf({ managed_by: 'pkg:support-desk' }), 'support-desk');
  for (const row of [{ managed_by: 'config' }, { managed_by: null }, {}, null, undefined, { managed_by: 'pkg:' }]) {
    assert.equal(m.packageOf(row), null, JSON.stringify(row));
  }
});

test('the hint and confirmation name the package', () => {
  assert.match(m.packageOwnedHint('support-desk'), /package "support-desk".*Detach/s);
  assert.doesNotMatch(m.packageOwnedHint('support-desk'), /Adapt/);
  assert.match(m.packageOwnedHint('support-desk', { adaptable: true }), /Adapt it.*detach it/s);
  const confirm = m.detachConfirmMessage('agent', 'support/triage', 'support-desk');
  assert.match(confirm, /^Detach agent "support\/triage" from package "support-desk"\?/);
  assert.match(confirm, /no longer updates it/);
  assert.match(confirm, /uninstalling the package leaves it/);
});

test('a detached note says from where, by whom and when', () => {
  assert.equal(m.detachedNote(null), null);
  assert.equal(m.detachedNote({}), null);
  assert.equal(
    m.detachedNote({ install_name: 'x', detached_by_email: 'a@example.com', detached_at: '2026-12-21T10:00:00+00:00' }),
    'Detached from package "x" by a@example.com on 2026-12-21.',
  );
  assert.equal(m.detachedNote({ install_name: 'x' }), 'Detached from package "x".');
});
