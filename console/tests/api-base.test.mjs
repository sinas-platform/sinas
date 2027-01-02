// Tests for console/src/lib/apiBase.ts resolveApiBase: where the console
// sends its API calls, from the address it was loaded at.
//
// Run: npm test (node:test; the module is transpiled with esbuild).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';

const entry = fileURLToPath(new URL('../src/lib/apiBase.ts', import.meta.url));
const { outputFiles } = await build({ entryPoints: [entry], bundle: true, format: 'esm', write: false, logLevel: 'silent' });
const m = await import(`data:text/javascript;base64,${Buffer.from(outputFiles[0].text).toString('base64')}`);

function at(href) {
  const u = new URL(href);
  return { protocol: u.protocol, hostname: u.hostname, port: u.port, origin: u.origin };
}

test('lite opened from another machine talks to the backend that served it', () => {
  assert.equal(m.resolveApiBase(at('http://sinas.internal:8000/ui/')), 'http://sinas.internal:8000');
  assert.equal(m.resolveApiBase(at('http://192.168.1.20:8000/ui/login')), 'http://192.168.1.20:8000');
});

test('lite or a port-forward on localhost stays same origin', () => {
  assert.equal(m.resolveApiBase(at('http://localhost:8000/ui/')), 'http://localhost:8000');
  assert.equal(m.resolveApiBase(at('http://localhost:9090/ui/')), 'http://localhost:9090');
});

test("the console's own port behind Caddy uses the same host's default port", () => {
  assert.equal(m.resolveApiBase(at('https://sinas.example.com:51245/ui/')), 'https://sinas.example.com');
  assert.equal(m.resolveApiBase(at('https://sinas.example.com/ui/')), 'https://sinas.example.com');
});

test('the dev console on localhost uses the conventional backend', () => {
  assert.equal(m.resolveApiBase(at('http://localhost:51245/ui/')), 'http://localhost:8000');
  assert.equal(m.resolveApiBase(at('http://localhost:5173/ui/'), true), 'http://localhost:8000');
});
