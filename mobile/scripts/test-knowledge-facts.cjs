/* global __dirname */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const React = require('react');
const { act, create } = require('react-test-renderer');
const ts = require('typescript');
globalThis.IS_REACT_ACT_ENVIRONMENT = true;

test('slow profile reads survive polling, time out independently and discard stale results', async (t) => {
  t.mock.timers.enable({ apis: ['setInterval', 'setTimeout'] });
  const calls = [];
  const mod = load(
    'KnowledgeFacts',
    (url, { signal }) =>
      new Promise((resolve, reject) => calls.push({ url, signal, resolve, reject })),
  );
  let screen;

  const profile = (query = '') =>
    React.createElement(mod.KnowledgeFacts, { subject: 'self', profile: true, query });
  const tick = (ms) => act(async () => t.mock.timers.tick(ms));
  const result = (statement) => ({
    knowledge: [{ knowledge_id: 'a', category: 'preference', statement, evidence: [] }],
  });
  const rendered = () => JSON.stringify(screen.toJSON());
  await act(async () => {
    screen = create(profile());
  });
  await tick(11000);
  assert.equal(calls.length, 2);
  const facts = calls.find((c) => c.url.includes('knowledge?'));
  const overview = calls.find((c) => c.url.includes('summary?'));
  await act(async () => facts.resolve(result('First fact')));
  assert.match(rendered(), /First fact/);
  assert.doesNotMatch(rendered(), /Spinner/);
  await act(async () => overview.reject(new Error('unavailable')));
  assert.match(rendered(), /First fact/);

  await act(async () => screen.update(profile('search')));
  assert.equal(calls.length, 3);
  const stalled = calls.at(-1);
  await tick(30001);
  assert.equal(stalled.signal.aborted, true);
  assert.match(rendered(), /Could not load facts/);
  assert.doesNotMatch(rendered(), /Spinner|No facts here yet/);
  await act(async () => screen.root.findByProps({ label: 'Refresh' }).props.onPress());
  await act(async () => calls.at(-1).resolve(result('New fact')));
  await act(async () => stalled.resolve(result('Old fact')));
  assert.match(rendered(), /New fact/);
  assert.doesNotMatch(rendered(), /Old fact|Could not load facts/);
  await tick(10000);
  const pending = calls.at(-1);
  assert.equal(pending.signal.aborted, false);
  await act(async () => screen.unmount());
  assert.equal(pending.signal.aborted, true);
});

function load(name, apiFetch, alert) {
  const mocks = {
    react: React,
    'react-native': {
      Text: 'Text',
      View: 'View',
      ActivityIndicator: 'Spinner',
      TextInput: 'Input',
      Alert: { alert },
    },
    '@/components/ArchiveEvidence': { ArchiveEvidence: 'Evidence' },
    '@react-navigation/native': { useFocusEffect: (fn) => React.useEffect(fn, [fn]) },
    '@/auth/AuthContext': { useAuth: () => ({ token: 'owner' }) },
    '@/hooks/useAppNotice': {
      useAppNotice: () => ({ showSuccess: () => {}, showError: assert.fail }),
    },
    '@/theme': { theme: { colors: {} } },
    '@/components/Card': { Card: 'Card' },
    '@/components/Button': { Button: 'Button' },
    '@/api/client': { apiFetch },
  };
  const code = ts.transpileModule(
    fs.readFileSync(path.join(__dirname, `../components/knowledge/${name}.tsx`), 'utf8'),
    {
      compilerOptions: {
        module: ts.ModuleKind.CommonJS,
        target: ts.ScriptTarget.ES2022,
        jsx: ts.JsxEmit.React,
        esModuleInterop: true,
      },
    },
  ).outputText;
  const mod = {};
  new Function('require', 'exports', code)((key) => mocks[key], mod);
  return mod;
}

test('About me creates arbitrary instructions, repairs aliases and demotes', async () => {
  const writes = [];
  let refreshes = 0;
  const { KnowledgeRules } = load('KnowledgeRules', async (url, options) => {
    if (!options.method)
      return {
        rules: [
          { rule_id: 'one', type: 'entity_alias', content: 'Use the short name', payload: {} },
        ],
      };
    writes.push([url, options.method, options.body && JSON.parse(options.body)]);
  });
  let screen;
  await act(async () => {
    screen = create(
      React.createElement(KnowledgeRules, { query: '', onChange: () => refreshes++ }),
    );
  });
  const press = (label) => act(async () => screen.root.findByProps({ label }).props.onPress());
  const type = (accessibilityLabel, value) =>
    act(async () => screen.root.findByProps({ accessibilityLabel }).props.onChangeText(value));
  await press('Add instruction');
  await type('Instruction', 'Use plain language');
  await press('Save instruction');
  await press('Edit instruction');
  assert.equal(screen.root.findByProps({ label: 'Save instruction' }).props.disabled, true);
  await type('Short name', 'Jo');
  await type('Full name', 'Jo Ellis');
  await press('Save instruction');
  await press('Keep as fact');
  assert.equal(refreshes, 3);
  assert.deepEqual(writes, [
    ['/mobile/rules', 'POST', { content: 'Use plain language' }],
    [
      '/mobile/rules/one',
      'PATCH',
      { content: 'Use the short name', alias_text: 'Jo', target_text: 'Jo Ellis' },
    ],
    ['/mobile/rules/one/demote', 'POST', undefined],
  ]);
  await act(async () => screen.unmount());
});

test('promotion requires confirmation and conflict review requests a filtered page', async () => {
  let confirm, screen;
  const calls = [];
  const { KnowledgeFacts } = load(
    'KnowledgeFacts',
    async (url, options) => {
      calls.push([url, options.body]);
      if (options.method) return {};
      return {
        knowledge: [
          {
            knowledge_id: 'fact',
            statement: 'Use plain language',
            status: 'current',
            category: 'preference',
            evidence: [],
          },
        ],
      };
    },
    (_, __, buttons) => {
      confirm = buttons[1].onPress;
    },
  );
  await act(async () => {
    screen = create(React.createElement(KnowledgeFacts, { profile: true }));
  });
  await act(async () => screen.root.findByProps({ label: 'Make instruction' }).props.onPress());
  assert.equal(calls.length, 1);
  await act(async () => confirm());
  assert.equal(calls[1][0], '/mobile/rules');
  assert.deepEqual(JSON.parse(calls[1][1]), {
    knowledge_id: 'fact',
    content: 'Use plain language',
  });
  await act(async () =>
    screen.root.findByProps({ label: 'Review conflicting facts' }).props.onPress(),
  );
  assert.match(calls[2][0], /conflicts_only=true/);
  await act(async () => screen.unmount());
});
