import path from "node:path";
import { fileURLToPath } from "node:url";
import type { NextConfig } from "next";

const frontendRoot = path.dirname(fileURLToPath(import.meta.url));
const workspaceRoot = path.resolve(frontendRoot, "..");

export function resolveBackendOrigin(
  env: Record<string, string | undefined> = process.env,
): string {
  const isProduction = env.NODE_ENV === "production";
  const configured = env.BACKEND_API_URL?.trim();

  if (isProduction) {
    if (!configured) {
      throw new Error(
        "BACKEND_API_URL must be configured as an https:// URL for production builds and runtime.",
      );
    }

    let parsed: URL;
    try {
      parsed = new URL(configured);
    } catch {
      throw new Error(
        "BACKEND_API_URL must be a valid https:// URL in production.",
      );
    }

    if (parsed.protocol !== "https:") {
      throw new Error("BACKEND_API_URL must use https:// in production.");
    }

    const host = parsed.hostname.toLowerCase();
    if (host === "localhost" || host === "127.0.0.1" || host === "::1") {
      throw new Error(
        "BACKEND_API_URL cannot point to localhost or loopback in production.",
      );
    }

    return configured.replace(/\/+$/, "");
  }

  const devOrigin =
    configured || env.NEXT_PUBLIC_API_URL?.trim() || "http://127.0.0.1:8000";

  return devOrigin.replace(/\/+$/, "");
}

const backendOrigin = resolveBackendOrigin();

const nextConfig: NextConfig = {
  turbopack: {
    root: workspaceRoot,
  },
  async rewrites() {
    return [
      {
        source: "/api/v1/:path*",
        destination: `${backendOrigin}/api/v1/:path*`,
      },
    ];
  },
};

export default nextConfig;
