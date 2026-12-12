"use client";

import { useState } from "react";
import Link from "next/link";
import { AlertCircle, Gauge, ShieldCheck } from "lucide-react";

import { TurnstileWidget } from "@/components/auth/turnstile-widget";
import { useAuth } from "@/components/providers/auth-provider";

export function QuotaStatusBanner() {
  const { user, quota, isLoading, verifyGuest } = useAuth();
  const [guestError, setGuestError] = useState<string | null>(null);
  const [guestExpired, setGuestExpired] = useState(false);
  const [isVerifying, setIsVerifying] = useState(false);
  const [resetKey, setResetKey] = useState(0);

  if (isLoading) {
    return null;
  }

  const handleTurnstileSuccess = async (token: string) => {
    setGuestError(null);
    setGuestExpired(false);
    setIsVerifying(true);
    try {
      const result = await verifyGuest(token);
      if (result.error) {
        setGuestError(result.error);
        setResetKey((prev) => prev + 1);
      }
    } finally {
      setIsVerifying(false);
    }
  };

  const handleTurnstileExpire = () => {
    setGuestExpired(true);
    setGuestError(null);
    setResetKey((prev) => prev + 1);
  };

  const handleTurnstileError = () => {
    setGuestError("Bot verification encountered an error. Please retry.");
  };

  // Unauthenticated visitor without a verified guest session cookie
  if (!user && !quota) {
    return (
      <div
        data-testid="guest-verification-card"
        className="rounded-xl border border-white/10 bg-background/45 p-4 text-xs"
      >
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-2 font-medium text-foreground">
            <ShieldCheck className="size-4 text-primary" aria-hidden="true" />
            <span>Guest Verification Required</span>
          </div>
          <Link
            href="/signup"
            className="text-[11px] font-medium text-primary hover:underline"
          >
            Sign up for 50/day
          </Link>
        </div>

        <p className="mt-1.5 text-muted-foreground">
          Complete verification below for free guest access (5 requests/day), or{" "}
          <Link href="/login" className="text-foreground underline">
            log in
          </Link>{" "}
          for higher daily limits.
        </p>

        <div className="mt-3">
          <TurnstileWidget
            onSuccess={(token) => void handleTurnstileSuccess(token)}
            onExpire={handleTurnstileExpire}
            onError={handleTurnstileError}
            resetKey={resetKey}
          />
        </div>

        {isVerifying && (
          <p className="mt-2 text-muted-foreground">
            Creating verified guest session...
          </p>
        )}

        {guestExpired && (
          <p role="alert" className="mt-2 text-amber-300">
            Verification expired. Please complete the challenge again.
          </p>
        )}

        {guestError && (
          <div
            role="alert"
            className="mt-2 flex items-center gap-1.5 text-destructive"
          >
            <AlertCircle className="size-3.5 shrink-0" aria-hidden="true" />
            <span>{guestError}</span>
          </div>
        )}
      </div>
    );
  }

  if (!quota) {
    return null;
  }

  const isExhausted = quota.remaining <= 0;

  return (
    <div
      data-testid="quota-status-banner"
      className={`rounded-xl border px-4 py-3 text-xs ${
        isExhausted
          ? "border-destructive/40 bg-destructive/10 text-destructive"
          : "border-white/10 bg-background/45 text-muted-foreground"
      }`}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Gauge
            className={`size-4 ${isExhausted ? "text-destructive" : "text-primary"}`}
            aria-hidden="true"
          />
          <span className="font-medium text-foreground">
            {quota.role === "registered" ? "Registered Quota" : "Guest Quota"}:
          </span>
          <span data-testid="quota-usage-text">
            {quota.used} / {quota.limit} used ({quota.remaining} remaining)
          </span>
        </div>

        {quota.role === "guest" && (
          <Link
            href="/signup"
            className="font-medium text-primary hover:underline"
          >
            Create an account for 50/day
          </Link>
        )}
      </div>

      {isExhausted && (
        <p className="mt-1.5 leading-relaxed">
          {quota.role === "guest"
            ? "You have reached your daily guest limit. Sign up or log in for a higher daily limit."
            : "You have reached your daily limit. Your quota will reset at the next UTC midnight."}
        </p>
      )}
    </div>
  );
}
