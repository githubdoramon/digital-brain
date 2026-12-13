/* global __dirname, Buffer, Response */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const ts = require('typescript');

function load(file, fetch) {
  const code = ts.transpileModule(fs.readFileSync(path.join(__dirname, file + '.ts'), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText;
  const result = {};
  new Function('exports', 'require', 'fetch', code)(result, load, fetch);
  return result;
}

const jwt = (sub, exp) => 'header.' + Buffer.from(JSON.stringify({ sub, exp })).toString('base64url') + '.sig';
const fresh = jwt('one', Date.now() / 1000 + 500);

test('expired token is refreshed before the first request and only once', async () => {
  let refreshes = 0;
  let requests = 0;
  const { apiFetch } = load('../api/client', async (_, options) => {
    requests++;
    assert.equal(options.headers.Authorization, 'Bearer ' + fresh);
    return new Response('Unauthorized', { status: 401 });
  });
  await assert.rejects(apiFetch('/test', {
    token: jwt('one', 1),
    onAuthExpired: async () => { refreshes++; return fresh; },
  }), { status: 401 });
  assert.equal(refreshes, 1);
  assert.equal(requests, 1);
});

test('a different account cannot receive the pending write', async () => {
  let requests = 0;
  const { apiFetch } = load('../api/client', async () => {
    requests++;
    return new Response('Unauthorized', { status: 401 });
  });
  for (const token of [jwt('one', 1), fresh]) {
    await assert.rejects(apiFetch('/test', {
      token, method: 'POST', onAuthExpired: async () => jwt('two', Date.now() / 1000 + 500),
    }), { status: 401 });
  }
  assert.equal(requests, 1);
});
