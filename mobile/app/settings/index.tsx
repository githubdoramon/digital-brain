import Ionicons from '@expo/vector-icons/Ionicons';
import * as Application from 'expo-application';
import Constants from 'expo-constants';
import { LinearGradient } from 'expo-linear-gradient';
import { useRouter } from 'expo-router';
import React from 'react';
import { Alert, Animated, Linking, Platform, StyleSheet, Text, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { API_BASE_URL } from '@/api/client';
import { useAuth } from '@/auth/AuthContext';
import { AppPressable as Pressable } from '@/components/AppPressable';
import { Button } from '@/components/Button';
import { Card } from '@/components/Card';
import {
  COLLAPSING_CONTENT_TOP_PADDING,
  COLLAPSING_SECONDARY_TITLE_BLOCK_HEIGHT,
  COLLAPSING_TOP_BAR_HEIGHT,
  CollapsingTopBar,
} from '@/components/CollapsingTopBar';
import { theme } from '@/theme';
import { BackgroundLocationControl } from './components/BackgroundLocationControl';

function formatBuildTimestamp(value: string | null | undefined): string {
  if (!value) {
    return 'Unknown';
  }
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) {
    return value;
  }
  return parsed.toLocaleString();
}

export default function SettingsScreen() {
  const router = useRouter();
  const { signOut } = useAuth();
  const insets = useSafeAreaInsets();
  const scrollY = React.useRef(new Animated.Value(0)).current;
  const appVersion =
    Application.nativeApplicationVersion ?? Constants.expoConfig?.version ?? 'Unknown';
  const buildNumber = Application.nativeBuildVersion ?? 'Unknown';
  const buildTimestamp = formatBuildTimestamp(
    (Constants.expoConfig?.extra as { buildTimestamp?: string } | undefined)?.buildTimestamp,
  );

  return (
    <LinearGradient colors={theme.gradients.sunrise} style={styles.container}>
      <Animated.ScrollView
        onScroll={Animated.event([{ nativeEvent: { contentOffset: { y: scrollY } } }], {
          useNativeDriver: false,
        })}
        scrollEventThrottle={16}
        contentContainerStyle={[
          styles.content,
          {
            paddingTop:
              insets.top +
              COLLAPSING_TOP_BAR_HEIGHT +
              COLLAPSING_CONTENT_TOP_PADDING +
              COLLAPSING_SECONDARY_TITLE_BLOCK_HEIGHT,
            paddingBottom: insets.bottom + 24,
          },
        ]}
      >
        {Platform.OS === 'android' && (
          <Card style={[styles.card, styles.navCard]}>
            <Pressable
              style={styles.navRow}
              onPress={() => router.push('/settings/glasses' as never)}
            >
              <View style={styles.textBlock}>
                <Text style={styles.rowTitle}>Glasses</Text>
                <Text style={styles.rowSubtitle}>
                  Pair Mentra Live, manage connection, and update firmware.
                </Text>
              </View>
              <Ionicons name="glasses-outline" size={20} color={theme.colors.mutedInk} />
            </Pressable>
          </Card>
        )}

        <Card style={[styles.card, styles.navCard]}>
          <Pressable
            style={styles.navRow}
            onPress={() => router.push('/settings/proposed-events' as never)}
          >
            <View style={styles.textBlock}>
              <Text style={styles.rowTitle}>Proposed items</Text>
              <Text style={styles.rowSubtitle}>
                Review suggested events, contacts, tasks, and projects.
              </Text>
            </View>
            <Ionicons name="chevron-forward" size={20} color={theme.colors.mutedInk} />
          </Pressable>
        </Card>

        <Card style={[styles.card, styles.navCard]}>
          <Pressable style={styles.navRow} onPress={() => router.push('/knowledge' as never)}>
            <View style={styles.textBlock}>
              <Text style={styles.rowTitle}>Knowledge</Text>
              <Text style={styles.rowSubtitle}>
                Explore what your Brain knows about people and things.
              </Text>
            </View>
            <Ionicons name="chevron-forward" size={20} color={theme.colors.mutedInk} />
          </Pressable>
        </Card>

        <Card style={[styles.card, styles.navCard]}>
          <Pressable style={styles.navRow} onPress={() => router.push('/settings/about-me')}>
            <View style={styles.textBlock}>
              <Text style={styles.rowTitle}>About me</Text>
              <Text style={styles.rowSubtitle}>
                View and manage what your Brain has learned about you.
              </Text>
            </View>
            <Ionicons name="chevron-forward" size={20} color={theme.colors.mutedInk} />
          </Pressable>
        </Card>

        <Card style={[styles.card, styles.navCard]}>
          <Pressable style={styles.navRow} onPress={() => router.push('/settings/news-topics')}>
            <View style={styles.textBlock}>
              <Text style={styles.rowTitle}>News topics</Text>
              <Text style={styles.rowSubtitle}>
                Manage tracked topics for your daily briefing news feed.
              </Text>
            </View>
            <Ionicons name="chevron-forward" size={20} color={theme.colors.mutedInk} />
          </Pressable>
        </Card>

        <Card style={[styles.card, styles.navCard]}>
          <Pressable
            accessibilityRole="link"
            style={styles.navRow}
            onPress={() => {
              void Linking.openURL(`${API_BASE_URL.replace(/\/+$/, '')}/system/calendars`).catch(
                () => Alert.alert('Could not open Calendar Sync', 'Please try again.'),
              );
            }}
          >
            <View style={styles.textBlock}>
              <Text style={styles.rowTitle}>Calendar sync</Text>
              <Text style={styles.rowSubtitle}>
                Connect Google or Microsoft 365 calendars in your browser.
              </Text>
            </View>
            <Ionicons name="open-outline" size={20} color={theme.colors.mutedInk} />
          </Pressable>
        </Card>

        <Card style={[styles.card, styles.navCard]}>
          <Pressable style={styles.navRow} onPress={() => router.push('/settings/notifications')}>
            <View style={styles.textBlock}>
              <Text style={styles.rowTitle}>Notifications</Text>
              <Text style={styles.rowSubtitle}>Choose alerts per type and delivery channel.</Text>
            </View>
            <Ionicons name="chevron-forward" size={20} color={theme.colors.mutedInk} />
          </Pressable>
        </Card>

        {Platform.OS === 'android' && <BackgroundLocationControl />}

        <Card style={[styles.card, styles.navCard]}>
          <Pressable
            style={styles.navRow}
            onPress={() => router.push('/settings/storage' as never)}
          >
            <View style={styles.textBlock}>
              <Text style={styles.rowTitle}>Storage location</Text>
              <Text style={styles.rowSubtitle}>
                Choose one Digital Brain folder for recordings, captures, and exports.
              </Text>
            </View>
            <Ionicons name="folder-open-outline" size={20} color={theme.colors.mutedInk} />
          </Pressable>
        </Card>

        <Card style={[styles.card, styles.versionCard]}>
          <Text style={styles.versionLabel}>App version</Text>
          <Text style={styles.versionValue}>{`${appVersion} (${buildNumber})`}</Text>
          <Text style={styles.versionLabel}>Build timestamp</Text>
          <Text style={styles.versionValue}>{buildTimestamp}</Text>
        </Card>

        <Button label="Sign out" onPress={signOut} variant="primary" style={styles.signOutButton} />
      </Animated.ScrollView>

      <CollapsingTopBar
        title="Settings"
        secondaryTitle="Control your Brain"
        scrollY={scrollY}
        onPressBack={() => router.back()}
      />
    </LinearGradient>
  );
}

const styles = StyleSheet.create({
  container: {
    flex: 1,
  },
  content: {
    paddingHorizontal: 24,
  },
  card: {
    borderRadius: theme.radius.xl,
    padding: 20,
  },
  textBlock: {
    flex: 1,
  },
  rowTitle: {
    fontSize: 16,
    fontWeight: '600',
    color: theme.colors.ink,
  },
  rowSubtitle: {
    marginTop: 6,
    fontSize: 13,
    color: theme.colors.mutedInk,
  },
  navCard: {
    marginTop: 16,
    padding: 0,
    overflow: 'hidden',
  },
  navRow: {
    borderRadius: theme.radius.xl,
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    padding: 20,
    gap: 12,
  },
  signOutButton: {
    marginTop: 20,
    alignSelf: 'stretch',
    borderRadius: theme.radius.md,
    paddingHorizontal: 18,
    backgroundColor: theme.colors.ink,
  },
  versionCard: {
    marginTop: 16,
    gap: 4,
  },
  versionLabel: {
    marginTop: 4,
    fontSize: 12,
    color: theme.colors.mutedInk,
    textTransform: 'uppercase',
    letterSpacing: 0.6,
  },
  versionValue: {
    fontSize: 14,
    color: theme.colors.ink,
    fontWeight: '600',
  },
});
