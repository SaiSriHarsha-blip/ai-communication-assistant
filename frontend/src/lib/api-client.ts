import axios, { type InternalAxiosRequestConfig } from "axios";
import { getSupabaseClient } from "@/lib/supabase/client";

type RetryableRequestConfig = InternalAxiosRequestConfig & {
  _authRetried?: boolean;
};

export const apiClient = axios.create({
  // Empty baseURL routes /api/v1/* through Next.js same-origin rewrites so
  // HttpOnly guest cookies work seamlessly without cross-site cookie issues.
  baseURL: "",
  withCredentials: true,
  headers: {
    Accept: "application/json",
    "Content-Type": "application/json",
  },
});

apiClient.interceptors.request.use(async (config) => {
  const supabase = getSupabaseClient();
  if (!supabase) {
    return config;
  }

  try {
    const { data } = await supabase.auth.getSession();
    const accessToken = data.session?.access_token;
    if (accessToken) {
      config.headers.set("Authorization", `Bearer ${accessToken}`);
    }
  } catch {
    // Proceed without Authorization header if session lookup fails.
  }

  return config;
});

apiClient.interceptors.response.use(
  (response) => response,
  async (error) => {
    if (!axios.isAxiosError(error) || error.response?.status !== 401) {
      return Promise.reject(error);
    }

    const originalRequest = error.config as RetryableRequestConfig | undefined;
    const supabase = getSupabaseClient();

    if (!originalRequest || originalRequest._authRetried || !supabase) {
      return Promise.reject(error);
    }

    const hadBearerAuth = Boolean(originalRequest.headers?.get?.("Authorization"));
    if (!hadBearerAuth) {
      return Promise.reject(error);
    }

    originalRequest._authRetried = true;

    try {
      const { data, error: refreshError } = await supabase.auth.refreshSession();
      const refreshedToken = data.session?.access_token;

      if (refreshError || !refreshedToken) {
        await supabase.auth.signOut({ scope: "local" });
        return Promise.reject(error);
      }

      originalRequest.headers.set("Authorization", `Bearer ${refreshedToken}`);
      return apiClient(originalRequest);
    } catch {
      await supabase.auth.signOut({ scope: "local" }).catch(() => undefined);
      return Promise.reject(error);
    }
  },
);

export default apiClient;
