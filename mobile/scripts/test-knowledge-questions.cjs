/* global __dirname */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const React = require('react');
const { act, create } = require('react-test-renderer');
const ts = require('typescript');
globalThis.IS_REACT_ACT_ENVIRONMENT = true;

test('review opens on demand, confirms one person, and restores archived questions', async () => {
  const calls = [];
  const actions = [];
  let confirm;
  const question = {
    key: 'one',
    version: 'v1',
    source_id: '101',
    part: 0,
    date: '2026-01-02',
    source_position: 1,
    source_total: 1,
    kind: 'message',
    excerpt: 'Alex likes hiking.',
    statement: 'Alex enjoys hiking.',
    missing: 'Which Alex?',
    contacts: [{ contact_id: 'alex', display_name: 'Alex Carter' }],
  };
  const mocks = {
    react: React,
    'react-native': {
      StyleSheet: { create: (x) => x },
      Text: 'Text',
      View: 'View',
      ActivityIndicator: 'Spinner',
      Alert: {
        alert: (_title, _body, buttons) => {
          confirm = buttons[1].onPress;
        },
      },
    },
    '@react-navigation/native': { useFocusEffect: (fn) => React.useEffect(fn, [fn]) },
    '@/auth/AuthContext': { useAuth: () => ({ token: 'owner' }) },
    '@/hooks/useAppNotice': {
      useAppNotice: () => ({ showSuccess: () => {}, showError: assert.fail }),
    },
    '@/theme': { theme: { colors: {} } },
    '@/components/Card': { Card: 'Card' },
    '@/components/ContactPicker': { ContactPicker: 'Picker' },
    '@/components/Button': { Button: 'Button' },
    '@/api/client': {
      apiFetch: async (url, options) => {
        assert.equal(options.token, 'owner');
        calls.push(url);
        if (options.method === 'POST') {
          actions.push(JSON.parse(options.body));
          return { ok: true };
        }
        return {
          offset: 0,
          active: 1,
          archived: 1,
          question: url.includes('counts_only=true') ? null : question,
        };
      },
    },
  };
  const code = ts.transpileModule(
    fs.readFileSync(path.join(__dirname, '../components/knowledge/KnowledgeQuestions.tsx'), 'utf8'),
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
  let screen;
  await act(async () => {
    screen = create(React.createElement(mod.KnowledgeQuestions));
  });
  const press = (label) => act(async () => screen.root.findByProps({ label }).props.onPress());
  assert.equal(calls.length, 1);
  assert.match(calls[0], /counts_only=true/);
  await press('Review questions (1)');
  await press('Alex Carter');
  assert.equal(actions.length, 0);
  await act(async () => confirm());
  assert.deepEqual(actions[0], {
    action: 'confirm',
    contact_id: 'alex',
    display_name: 'Alex Carter',
    key: 'one',
    version: 'v1',
    source_id: '101',
    part: 0,
  });
  await press('Archive question');
  await press('Archived (1)');
  assert.equal(screen.root.findAllByType('Picker').length, 0);
  await press('Restore question');
  assert.deepEqual(
    actions.map((a) => a.action),
    ['confirm', 'archive', 'restore'],
  );
  await act(async () => screen.unmount());
});
