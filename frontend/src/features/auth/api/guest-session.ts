import apiClient from "@/lib/api-client";

export type GuestSessionResponse = {
  authenticated: boolean;
  role: "guest";
  guest_id: string;
  expires_in: number;
};

export type QuotaStatusResponse = {
  role: "guest" | "registered";
  limit: number;
  used: number;
  remaining: number;
  reset_at: string;
};

export async function createGuestSession(
  turnstileToken: string,
): Promise<GuestSessionResponse> {
  const response = await apiClient.post<GuestSessionResponse>(
    "/api/v1/auth/guest-session",
    {
      turnstile_token: turnstileToken,
    },
  );
  return response.data;
}

export async function fetchQuotaStatus(): Promise<QuotaStatusResponse> {
  const response = await apiClient.get<QuotaStatusResponse>("/api/v1/me/quota");
  return response.data;
}
