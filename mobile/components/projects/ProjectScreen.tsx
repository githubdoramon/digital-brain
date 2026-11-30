import React from 'react';
import { useRouter } from 'expo-router';
import { LinearGradient } from 'expo-linear-gradient';
import {
  Animated,
  KeyboardAvoidingView,
  Platform,
  StyleSheet,
  Text,
  TextInput,
  View,
} from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { AppPressable } from '@/components/AppPressable';
import { PROJECT_STATUSES, type ProjectStatus } from './data';
import { Button } from '@/components/Button';
import { Card } from '@/components/Card';
import {
  COLLAPSING_CONTENT_TOP_PADDING,
  COLLAPSING_SECONDARY_TITLE_BLOCK_HEIGHT,
  COLLAPSING_TOP_BAR_HEIGHT,
  CollapsingTopBar,
} from '@/components/CollapsingTopBar';
import { theme } from '@/theme';

export function ProjectScreen({ title, children }: React.PropsWithChildren<{ title: string }>) {
  const router = useRouter();
  const insets = useSafeAreaInsets();
  const scrollY = React.useRef(new Animated.Value(0)).current;
  return (
    <LinearGradient colors={theme.gradients.sunrise} style={{ flex: 1 }}>
      <KeyboardAvoidingView
        style={{ flex: 1 }}
        behavior={Platform.OS === 'ios' ? 'padding' : 'height'}
      >
        <Animated.ScrollView
          automaticallyAdjustKeyboardInsets
          keyboardShouldPersistTaps="handled"
          keyboardDismissMode="on-drag"
          onScroll={Animated.event([{ nativeEvent: { contentOffset: { y: scrollY } } }], {
            useNativeDriver: false,
          })}
          scrollEventThrottle={16}
          contentContainerStyle={{
            paddingHorizontal: 20,
            gap: 14,
            paddingBottom: insets.bottom + 48,
            paddingTop:
              insets.top +
              COLLAPSING_TOP_BAR_HEIGHT +
              COLLAPSING_CONTENT_TOP_PADDING +
              COLLAPSING_SECONDARY_TITLE_BLOCK_HEIGHT,
          }}
        >
          {children}
        </Animated.ScrollView>
      </KeyboardAvoidingView>
      <CollapsingTopBar
        title="Your Brain"
        secondaryTitle={title}
        scrollY={scrollY}
        onPressBack={() => router.back()}
      />
    </LinearGradient>
  );
}

type EditorProps = {
  title?: string;
  description?: string;
  goal?: string;
  status?: ProjectStatus;
  busy: boolean;
  submitLabel: string;
  onSave: (title: string, description: string, goal: string, status: ProjectStatus) => void;
  onCancel: () => void;
};
export function ProjectEditor(props: EditorProps) {
  const [status, setStatus] = React.useState<ProjectStatus>(props.status ?? 'planned');
  const [title, setTitle] = React.useState(props.title ?? '');
  const [goal, setGoal] = React.useState(props.goal ?? '');
  const [description, setDescription] = React.useState(props.description ?? '');
  return (
    <Card style={styles.card}>
      <TextInput
        style={styles.input}
        accessibilityLabel="Project name"
        placeholder="Project name"
        placeholderTextColor={theme.colors.mutedInk}
        value={title}
        maxLength={2000}
        onChangeText={setTitle}
      />
      <TextInput
        style={[styles.input, { minHeight: 84, textAlignVertical: 'top' }]}
        multiline
        accessibilityLabel="Project goal"
        placeholder="What outcome are you working toward?"
        placeholderTextColor={theme.colors.mutedInk}
        value={goal}
        maxLength={2000}
        onChangeText={setGoal}
      />
      <TextInput
        style={[styles.input, { minHeight: 84, textAlignVertical: 'top' }]}
        multiline
        accessibilityLabel="Project description"
        placeholder="Description (optional)"
        placeholderTextColor={theme.colors.mutedInk}
        value={description}
        maxLength={2000}
        onChangeText={setDescription}
      />
      <Text style={styles.body}>Status</Text>
      <View style={styles.actions} accessibilityRole="radiogroup">
        {(Object.keys(PROJECT_STATUSES) as ProjectStatus[]).map((value) => (
          <AppPressable
            key={value}
            accessibilityRole="radio"
            accessibilityState={{ checked: status === value }}
            onPress={() => setStatus(value)}
            style={[styles.chip, status === value && styles.selected]}
          >
            <Text style={styles.body}>{PROJECT_STATUSES[value]}</Text>
          </AppPressable>
        ))}
      </View>
      <View style={styles.actions}>
        <Button
          label={props.submitLabel}
          disabled={!title.trim()}
          loading={props.busy}
          onPress={() => props.onSave(title.trim(), description.trim(), goal.trim(), status)}
        />
        <Button label="Cancel" variant="clear" disabled={props.busy} onPress={props.onCancel} />
      </View>
    </Card>
  );
}

export const styles = StyleSheet.create({
  card: { padding: 16, gap: 10 },
  actions: { flexDirection: 'row', flexWrap: 'wrap', alignItems: 'center', gap: 8 },
  title: { color: theme.colors.ink, fontSize: 18, fontWeight: '600' },
  body: { color: theme.colors.mutedInk, fontSize: 15 },
  input: {
    backgroundColor: theme.colors.card,
    borderColor: theme.colors.line,
    borderWidth: 1,
    borderRadius: theme.radius.md,
    padding: 12,
    fontSize: 16,
    color: theme.colors.ink,
  },
  chip: {
    paddingHorizontal: 12,
    paddingVertical: 10,
    borderRadius: theme.radius.md,
    backgroundColor: theme.colors.card,
    borderWidth: 1,
    borderColor: theme.colors.line,
  },
  selected: { backgroundColor: theme.colors.paleTeal, borderColor: theme.colors.teal },
});
