import { GoogleSignin } from '@react-native-google-signin/google-signin';
import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
import * as SecureStore from 'expo-secure-store';
import { Alert, AppState } from 'react-native';

import { API_BASE_URL, setAgendaChangeListener, apiFetch, setAuthDiagnosticsProvider, setAuthRefreshHandler, setAuthTokenProvider } from '@/api/client';
import { configureGoogleSignIn } from '@/auth/googleSignin';
import { AUTH_EMAIL_KEY, AUTH_NAME_KEY, AUTH_PHOTO_KEY, AUTH_TOKEN_KEY } from '@/auth/storageKeys';
import { getTokenDiagnostics } from '@/auth/tokenDiagnostics';
import { syncGlassesSignedIn } from '@/glasses/runtime';
import RuntimeNative from '@/modules/digital-brain-runtime/src';

type AuthContextValue = {
  token: string | null;
  isLoading: boolean;
  isSigningIn: boolean;
  email: string | null;
  name: string | null;
  photo: string | null;
  authFetch: (path: string, options?: RequestInit) => Promise<unknown>;
  refreshToken: () => Promise<string | null>;
  signInWithGoogle: () => Promise<void>;
  signOut: () => Promise<void>;
};

const AuthContext = createContext<AuthContextValue | undefined>(undefined);

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [token, setToken] = useState<string | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  const [isSigningIn, setIsSigningIn] = useState(false);
  const [email, setEmail] = useState<string | null>(null);
  const [name, setName] = useState<string | null>(null);
  const [photo, setPhoto] = useState<string | null>(null);
  const tokenRef = useRef<string | null>(null);
  const refreshPromiseRef = useRef<Promise<string | null> | null>(null);
  useEffect(() => {
    configureGoogleSignIn();
  }, []);

  useEffect(() => {
    if (isLoading || !RuntimeNative?.setRuntimeAccount) return;
    let active = true;
    const sync = async () => {
      const account = token ? await apiFetch('/mobile/account', { token, retryOnAuthExpired: false }) : null;
      if (active) await RuntimeNative?.setRuntimeAccount(account?.accountId ?? null, account?.subject ?? null,
        account?.storageKey ?? null, account?.originalInstallationOwner === true, API_BASE_URL,
        process.env.EXPO_PUBLIC_GOOGLE_WEB_CLIENT_ID ?? '');
    };
    let needsBinding = true;
    const installBinding = () => {
      if (!active || !needsBinding) return;
      needsBinding = false;
      void sync().catch(() => {
        needsBinding = true;
        console.warn('Could not sync the signed-in account');
      });
    };
    installBinding();
    const foreground = AppState.addEventListener('change', state => {
      if (state === 'active') installBinding();
    });
    setAgendaChangeListener(() => {
      void RuntimeNative?.refreshMyDay?.().catch(() => console.warn('My Day could not refresh'));
    });
    return () => { active = false; foreground.remove(); setAgendaChangeListener(null); };
  }, [isLoading, token]);

  const refreshToken = useCallback(() => {
    if (refreshPromiseRef.current) {
      return refreshPromiseRef.current;
    }

    refreshPromiseRef.current = (async () => {
      try {
        console.info('[auth] refreshToken started');
        const userInfo = await GoogleSignin.signInSilently();
        const tokens = await GoogleSignin.getTokens();
        const idToken = tokens.idToken;
        if (!idToken) {
          throw new Error('Google sign-in did not return an ID token.');
        }
        console.info('[auth] refreshToken success', {
          hasEmail: userInfo.type === 'success' ? Boolean(userInfo.data.user.email) : false,
        });
        setToken(idToken);
        await SecureStore.setItemAsync(AUTH_TOKEN_KEY, idToken);
        const userEmail = userInfo.type === 'success' ? userInfo.data.user.email : null;
        const userName = userInfo.type === 'success' ? userInfo.data.user.name ?? null : null;
        const userPhoto = userInfo.type === 'success' ? userInfo.data.user.photo ?? null : null;
        if (userEmail) {
          setEmail(userEmail);
          await SecureStore.setItemAsync(AUTH_EMAIL_KEY, userEmail);
        }
        if (userName) {
          setName(userName);
          await SecureStore.setItemAsync(AUTH_NAME_KEY, userName);
        }
        if (userPhoto) {
          setPhoto(userPhoto);
          await SecureStore.setItemAsync(AUTH_PHOTO_KEY, userPhoto);
        }
        return idToken;
      } catch (error) {
        const errorCode = (error as { code?: string } | undefined)?.code;
        console.warn('[auth] token refresh failed', error);
        if (errorCode === 'ASYNC_OP_IN_PROGRESS') {
          return tokenRef.current;
        }
        setToken(null);
        setEmail(null);
        setName(null);
        setPhoto(null);
        await SecureStore.deleteItemAsync(AUTH_TOKEN_KEY);
        await SecureStore.deleteItemAsync(AUTH_EMAIL_KEY);
        await SecureStore.deleteItemAsync(AUTH_NAME_KEY);
        await SecureStore.deleteItemAsync(AUTH_PHOTO_KEY);
        try {
          await GoogleSignin.signOut();
        } catch (signOutError) {
          console.warn('[auth] sign out failed', signOutError);
        }
        return null;
      } finally {
        refreshPromiseRef.current = null;
      }
    })();

    return refreshPromiseRef.current;
  }, []);

  useEffect(() => {
    tokenRef.current = token;
  }, [token]);

  useEffect(() => {
    setAuthTokenProvider(() => tokenRef.current);
    setAuthRefreshHandler(refreshToken);
    setAuthDiagnosticsProvider(() => getTokenDiagnostics(tokenRef.current));
  }, [refreshToken]);

  useEffect(() => {
    let mounted = true;
    (async () => {
      if (mounted) {
        const storedToken = await SecureStore.getItemAsync(AUTH_TOKEN_KEY);
        const storedEmail = await SecureStore.getItemAsync(AUTH_EMAIL_KEY);
        const storedName = await SecureStore.getItemAsync(AUTH_NAME_KEY);
        const storedPhoto = await SecureStore.getItemAsync(AUTH_PHOTO_KEY);
        console.info('[auth] restore session', {
          hasStoredToken: Boolean(storedToken),
          hasStoredEmail: Boolean(storedEmail),
          storedPhoto
        });
        setToken(storedToken);
        setEmail(storedEmail);
        setName(storedName);
        setPhoto(storedPhoto);
        setIsLoading(false);
        if (storedToken) {
          await refreshToken();
        }
      }
    })();
    return () => {
      mounted = false;
    };
  }, [refreshToken]);

  const signInWithGoogle = useCallback(async () => {
    setIsSigningIn(true);
    try {
      console.info('[auth] signInWithGoogle started');
      await GoogleSignin.hasPlayServices({ showPlayServicesUpdateDialog: true });
      const response = await GoogleSignin.signIn();
      const tokens = await GoogleSignin.getTokens();
      const idToken = tokens.idToken;
      if (!idToken) {
        throw new Error('Google sign-in did not return an ID token.');
      }
      try {
        await apiFetch('/mobile/system/versions', { token: idToken, onAuthExpired: refreshToken });
      } catch (error) {
        const status = (error as Error & { status?: number; authExpired?: boolean }).status;
        const authExpired = (error as Error & { authExpired?: boolean }).authExpired;
        console.warn('[auth] sign-in validation failed', {
          status,
          authExpired,
        });
        if (status === 403) {
          await GoogleSignin.revokeAccess();
          await GoogleSignin.signOut();
          await SecureStore.deleteItemAsync(AUTH_TOKEN_KEY);
          setToken(null);
          Alert.alert('Access denied', 'Your account is not authorized to use this app.');
        } else if (authExpired) {
          await GoogleSignin.revokeAccess();
          await GoogleSignin.signOut();
          await SecureStore.deleteItemAsync(AUTH_TOKEN_KEY);
          setToken(null);
          Alert.alert('Session expired', 'Please sign in again.');
        }
        throw error;
      }
      console.info('[auth] signInWithGoogle success');
      if (response.type !== 'success') {
        return;
      }
      setToken(idToken);
      const email = response.data.user.email;
      const userName = response.data.user.name ?? null;
      const userPhoto = response.data.user.photo ?? null;
      setEmail(email);
      setName(userName);
      setPhoto(userPhoto);
      await SecureStore.setItemAsync(AUTH_TOKEN_KEY, idToken);
      await SecureStore.setItemAsync(AUTH_EMAIL_KEY, email);
      if (userName) {
        await SecureStore.setItemAsync(AUTH_NAME_KEY, userName);
      }
      if (userPhoto) {
        await SecureStore.setItemAsync(AUTH_PHOTO_KEY, userPhoto);
      }
    } catch (error) {
      console.error(error);
      throw error;
    } finally {
      setIsSigningIn(false);
    }
  }, [refreshToken]);

  const signOut = useCallback(async () => {
    console.info('[auth] signOut');
    await RuntimeNative?.setRuntimeAccount?.(null, null, null, false, API_BASE_URL, '');
    await syncGlassesSignedIn(false);
    setToken(null);
    setEmail(null);
    setName(null);
    setPhoto(null);
    await GoogleSignin.signOut();
    await SecureStore.deleteItemAsync(AUTH_TOKEN_KEY);
    await SecureStore.deleteItemAsync(AUTH_EMAIL_KEY);
    await SecureStore.deleteItemAsync(AUTH_NAME_KEY);
    await SecureStore.deleteItemAsync(AUTH_PHOTO_KEY);
  }, []);

  const authFetch = useCallback(
    async (path: string, options: RequestInit = {}) =>
      apiFetch(path, { ...options, token, onAuthExpired: refreshToken }),
    [token, refreshToken],
  );

  const value = useMemo(
    () => ({
      token,
      isLoading,
      email,
      name,
      photo,
      isSigningIn,
      authFetch,
      refreshToken,
      signInWithGoogle,
      signOut,
    }),
    [token, isLoading, email, name, photo, isSigningIn, authFetch, refreshToken, signInWithGoogle, signOut],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth() {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error('useAuth must be used within AuthProvider');
  }
  return ctx;
}
