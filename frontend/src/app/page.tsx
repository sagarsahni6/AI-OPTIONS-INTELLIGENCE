"use client";

import { useEffect } from "react";
import { useRouter } from "next/navigation";
import { getStoredAccessToken } from "@/lib/api";

/**
 * Root entry: signed-in operators go to the dashboard; signed-out visitors
 * go to /login with the destination preserved (`next=/dashboard`) instead
 * of landing on a fake default dashboard (M3). Auth lives in localStorage,
 * so the check runs client-side.
 */
export default function HomePage() {
  const router = useRouter();

  useEffect(() => {
    if (getStoredAccessToken()) {
      router.replace("/dashboard");
    } else {
      router.replace(`/login?next=${encodeURIComponent("/dashboard")}`);
    }
  }, [router]);

  return (
    <main className="min-h-screen flex items-center justify-center bg-terminal-bg text-terminal-text">
      <p role="status" className="text-sm text-terminal-muted">
        Loading terminal…
      </p>
    </main>
  );
}
