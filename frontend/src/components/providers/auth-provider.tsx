"use client";

import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
} from "react";
import type { Session, User } from "@supabase/supabase-js";
import axios from "axios";
import {
  createGuestSession,
  fetchQuotaStatus,
  type QuotaStatusResponse,
} from "@/features/auth/api/guest-session";
import {
  getSupabaseClient,
  isSupabaseConfigured,
} from "@/lib/supabase/client";

type AuthResult = {
  error: string | null;
  requiresEmailConfirmation?: boolean;
};

type AuthContextValue = {
  user: User | null;
  session: Session | null;
  quota: QuotaStatusResponse | null;
  isLoading: boolean;
  isQuotaLoading: boolean;
  isConfigured: boolean;
  signIn: (email: string, password: string) => Promise<AuthResult>;
  signUp: (email: string, password: string) => Promise<AuthResult>;
  signOut: () => Promise<void>;
  refreshQuota: () => Promise<QuotaStatusResponse | null>;
  verifyGuest: (turnstileToken: string) => Promise<{ error: string | null }>;
};

const AuthContext = createContext<AuthContextValue | null>(null);

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error("useAuth must be used within an AuthProvider");
  }
  return ctx;
}

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [user, setUser] = useState<User | null>(null);
  const [session, setSession] = useState<Session | null>(null);
  const [quota, setQuota] = useState<QuotaStatusResponse | null>(null);
  const [isLoading, setIsLoading] = useState<boolean>(true);
  const [isQuotaLoading, setIsQuotaLoading] = useState<boolean>(false);
  const isConfigured = isSupabaseConfigured();

  const refreshQuota = useCallback(async (): Promise<QuotaStatusResponse | null> => {
    setIsQuotaLoading(true);
    try {
      const nextQuota = await fetchQuotaStatus();
      setQuota(nextQuota);
      return nextQuota;
    } catch (err) {
      if (axios.isAxiosError(err) && err.response?.status === 401) {
        setQuota(null);
      }
      return null;
    } finally {
      setIsQuotaLoading(false);
    }
  }, []);

  useEffect(() => {
    const supabase = getSupabaseClient();
    if (!supabase) {
      setIsLoading(false);
      void refreshQuota();
      return;
    }

    let isMounted = true;

    void supabase.auth
      .getSession()
      .then(({ data }) => {
        if (!isMounted) return;
        setSession(data.session ?? null);
        setUser(data.session?.user ?? null);
        setIsLoading(false);
        void refreshQuota();
      })
      .catch(() => {
        if (!isMounted) return;
        setSession(null);
        setUser(null);
        setIsLoading(false);
        void refreshQuota();
      });

    const {
      data: { subscription },
    } = supabase.auth.onAuthStateChange((_event, nextSession) => {
      setSession(nextSession ?? null);
      setUser(nextSession?.user ?? null);
      setIsLoading(false);
      void refreshQuota();
    });

    return () => {
      isMounted = false;
      subscription.unsubscribe();
    };
  }, [refreshQuota]);

  const signIn = useCallback(
    async (email: string, password: string): Promise<AuthResult> => {
      const supabase = getSupabaseClient();
      if (!supabase) {
        return { error: "Authentication service is not configured." };
      }

      const { data, error } = await supabase.auth.signInWithPassword({
        email,
        password,
      });

      if (error) {
        return { error: error.message };
      }

      setSession(data.session ?? null);
      setUser(data.user ?? null);
      await refreshQuota();
      return { error: null };
    },
    [refreshQuota],
  );

  const signUp = useCallback(
    async (email: string, password: string): Promise<AuthResult> => {
      const supabase = getSupabaseClient();
      if (!supabase) {
        return { error: "Authentication service is not configured." };
      }

      const { data, error } = await supabase.auth.signUp({
        email,
        password,
      });

      if (error) {
        return { error: error.message };
      }

      if (data.session) {
        setSession(data.session);
        setUser(data.user ?? null);
        await refreshQuota();
        return { error: null, requiresEmailConfirmation: false };
      }

      return { error: null, requiresEmailConfirmation: true };
    },
    [refreshQuota],
  );

  const signOut = useCallback(async (): Promise<void> => {
    const supabase = getSupabaseClient();
    if (!supabase) {
      setSession(null);
      setUser(null);
      setQuota(null);
      return;
    }

    try {
      await supabase.auth.signOut();
    } finally {
      setSession(null);
      setUser(null);
      await refreshQuota();
    }
  }, [refreshQuota]);

  const verifyGuest = useCallback(
    async (turnstileToken: string): Promise<{ error: string | null }> => {
      if (user) {
        return { error: null };
      }

      try {
        await createGuestSession(turnstileToken);
        await refreshQuota();
        return { error: null };
      } catch (err) {
        if (axios.isAxiosError(err)) {
          const data = err.response?.data as
            | { error?: string; detail?: string }
            | undefined;
          return {
            error:
              data?.error ||
              data?.detail ||
              "Guest verification failed. Please try again.",
          };
        }
        return { error: "Guest verification failed. Please try again." };
      }
    },
    [user, refreshQuota],
  );

  const value = useMemo<AuthContextValue>(
    () => ({
      user,
      session,
      quota,
      isLoading,
      isQuotaLoading,
      isConfigured,
      signIn,
      signUp,
      signOut,
      refreshQuota,
      verifyGuest,
    }),
    [
      user,
      session,
      quota,
      isLoading,
      isQuotaLoading,
      isConfigured,
      signIn,
      signUp,
      signOut,
      refreshQuota,
      verifyGuest,
    ],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}
