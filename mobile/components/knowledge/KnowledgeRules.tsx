import React from 'react';
import { useFocusEffect } from '@react-navigation/native';
import { Alert, Text, TextInput, View } from 'react-native';
import { apiFetch } from '@/api/client';
import { useAuth } from '@/auth/AuthContext';
import { Button } from '@/components/Button';
import { Card } from '@/components/Card';
import { useAppNotice } from '@/hooks/useAppNotice';
import { theme } from '@/theme';

type Rule = {
  rule_id: string;
  type: string;
  content: string;
  conflict?: boolean;
  payload?: { alias_text?: string; target_text?: string };
};

const field = {
  color: theme.colors.ink,
  fontSize: 16,
  padding: 14,
  borderWidth: 1,
  borderRadius: 14,
  borderColor: theme.colors.teal,
};

export function KnowledgeRules({ onChange, query }: { onChange: () => void; query: string }) {
  const { token } = useAuth();
  const { showError, showSuccess } = useAppNotice();
  const [rules, setRules] = React.useState<Rule[]>([]);
  const [failed, setFailed] = React.useState(false);
  const [busy, setBusy] = React.useState(false);
  const [editing, setEditing] = React.useState<Rule | null>(null);
  const [text, setText] = React.useState('');
  const [alias, setAlias] = React.useState('');
  const [target, setTarget] = React.useState('');
  useFocusEffect(
    React.useCallback(() => {
      let active = true;
      const controller = new AbortController();
      const timeout = setTimeout(() => {
        if (active) {
          controller.abort();
          setFailed(true);
        }
      }, 30000);
      void (
        apiFetch('/mobile/rules', { token, signal: controller.signal }) as Promise<{
          rules: Rule[];
        }>
      )
        .then((result) => {
          if (active) {
            setRules(result.rules);
            setFailed(false);
          }
        })
        .catch(() => {
          if (active) setFailed(true);
        })
        .finally(() => clearTimeout(timeout));
      return () => {
        active = false;
        clearTimeout(timeout);
        controller.abort();
      };
    }, [token]),
  );
  React.useEffect(() => {
    setRules([]);
    setEditing(null);
  }, [token]);

  const open = (rule: Rule) => {
    setEditing(rule);
    setText(rule.content);
    setAlias(rule.payload?.alias_text ?? '');
    setTarget(rule.payload?.target_text ?? '');
  };
  const submit = async (rule: Rule, action: 'save' | 'demote' | 'remove') => {
    setBusy(true);
    const path = rule.rule_id ? '/' + encodeURIComponent(rule.rule_id) : '';
    try {
      await apiFetch('/mobile/rules' + path + (action === 'demote' ? '/demote' : ''), {
        token,
        method: action === 'remove' ? 'DELETE' : action === 'save' && path ? 'PATCH' : 'POST',
        body:
          action === 'save'
            ? JSON.stringify({
                content: text.trim(),
                ...(rule.type === 'entity_alias'
                  ? { alias_text: alias.trim(), target_text: target.trim() }
                  : {}),
              })
            : undefined,
      });
      setEditing(null);
      onChange();
      showSuccess(
        action === 'save'
          ? 'Instruction saved.'
          : action === 'demote'
            ? 'Kept as a learned fact.'
            : 'Instruction removed.',
      );
    } catch {
      showError('Could not update your instructions. Please try again.');
    } finally {
      setBusy(false);
    }
  };
  const remove = (rule: Rule) =>
    Alert.alert('Delete this instruction and its fact?', rule.content, [
      { text: 'Cancel', style: 'cancel' },
      { text: 'Delete', style: 'destructive', onPress: () => void submit(rule, 'remove') },
    ]);
  const isAlias = editing?.type === 'entity_alias';
  const matches = rules.filter((r) => r.content.toLowerCase().includes(query.trim().toLowerCase()));
  return (
    <Card style={{ padding: 20, gap: 14 }}>
      <Text style={{ color: theme.colors.ink, fontSize: 18, fontWeight: '600' }}>
        Your instructions
      </Text>
      <Text style={{ color: theme.colors.mutedInk }}>
        These take priority over what your Brain learns.
      </Text>
      {failed ? (
        <Button label="Retry loading instructions" variant="secondary" onPress={onChange} />
      ) : null}
      {editing ? (
        <View style={{ gap: 10 }}>
          <TextInput
            accessibilityLabel="Instruction"
            placeholder="What should your Brain always do?"
            style={field}
            multiline
            maxLength={4000}
            value={text}
            onChangeText={setText}
            editable={!busy}
          />
          {isAlias ? (
            <>
              <Text style={{ color: theme.colors.ink }}>When I say</Text>
              <TextInput
                accessibilityLabel="Short name"
                placeholder="Short name"
                style={field}
                value={alias}
                onChangeText={setAlias}
                maxLength={256}
                editable={!busy}
              />
              <Text style={{ color: theme.colors.ink }}>I mean</Text>
              <TextInput
                accessibilityLabel="Full name"
                placeholder="Full name"
                style={field}
                value={target}
                onChangeText={setTarget}
                maxLength={512}
                editable={!busy}
              />
            </>
          ) : null}
          <Button
            label="Save instruction"
            disabled={busy || !text.trim() || (isAlias && (!alias.trim() || !target.trim()))}
            onPress={() => void submit(editing, 'save')}
          />
          <Button
            label="Cancel"
            variant="secondary"
            disabled={busy}
            onPress={() => setEditing(null)}
          />
        </View>
      ) : (
        <>
          <Button
            label="Add instruction"
            disabled={busy}
            onPress={() => open({ rule_id: '', content: '', type: 'instruction' })}
          />
          {matches.map((rule) => (
            <View key={rule.rule_id} style={{ gap: 8 }}>
              <Text style={{ color: theme.colors.ink, fontSize: 16, lineHeight: 24 }}>
                {rule.content}
              </Text>
              {rule.type === 'entity_alias' ? (
                <Text style={{ color: theme.colors.teal }}>
                  {rule.conflict
                    ? 'This name has conflicting instructions. Review both names.'
                    : rule.payload?.alias_text && rule.payload.target_text
                      ? rule.payload.alias_text + ' → ' + rule.payload.target_text
                      : 'Edit to confirm the short name and full name.'}
                </Text>
              ) : null}
              <View style={{ flexDirection: 'row', flexWrap: 'wrap', gap: 8 }}>
                <Button
                  label="Edit instruction"
                  variant="secondary"
                  disabled={busy}
                  onPress={() => open(rule)}
                />
                <Button
                  label="Keep as fact"
                  variant="secondary"
                  disabled={busy}
                  onPress={() => void submit(rule, 'demote')}
                />
                <Button
                  label="Remove instruction"
                  variant="secondary"
                  disabled={busy}
                  onPress={() => remove(rule)}
                />
              </View>
            </View>
          ))}
        </>
      )}
    </Card>
  );
}
