"use client";

import Link from "next/link";
import { LogOut, User } from "lucide-react";

import { useAuth } from "@/components/providers/auth-provider";
import { Button } from "@/components/ui/button";

export function NavbarAuthControls() {
  const { user, isLoading, signOut } = useAuth();

  if (isLoading) {
    return null;
  }

  if (user) {
    return (
      <div className="flex items-center gap-2">
        <span
          data-testid="auth-user-email"
          className="hidden items-center gap-1.5 rounded-lg border border-white/10 bg-white/5 px-2.5 py-1.5 text-xs font-medium text-foreground sm:inline-flex"
        >
          <User aria-hidden="true" className="size-3.5 text-primary" />
          <span className="max-w-[160px] truncate">{user.email}</span>
        </span>
        <Button
          type="button"
          variant="outline"
          size="sm"
          onClick={() => void signOut()}
          className="border-white/10 bg-white/5 text-foreground hover:bg-white/10"
        >
          <LogOut aria-hidden="true" className="size-3.5" />
          Log out
        </Button>
      </div>
    );
  }

  return (
    <div className="flex items-center gap-2">
      <Button asChild variant="ghost" size="sm">
        <Link href="/login">Log in</Link>
      </Button>
      <Button asChild size="sm">
        <Link href="/signup">Sign up</Link>
      </Button>
    </div>
  );
}
