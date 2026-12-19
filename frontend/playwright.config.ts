import fs from "node:fs";
import path from "node:path";
import { defineConfig, devices } from "@playwright/test";

function resolveChromiumPath(): string | undefined {
  const localAppData = process.env.LOCALAPPDATA;
  if (!localAppData) return undefined;
  const fallback = path.join(
    localAppData,
    "ms-playwright",
    "chromium-1228",
    "chrome-win64",
    "chrome.exe"
  );
  return fs.existsSync(fallback) ? fallback : undefined;
}

const executablePath = resolveChromiumPath();

export default defineConfig({
  testDir: "./tests",
  timeout: 45_000,
  // CI (D5): serve the production build for the backend-free smoke/axe
  // specs. Locally, developers run `npm run dev` themselves as before.
  webServer: process.env.CI
    ? {
        command: "npm run start",
        port: 3000,
        reuseExistingServer: false,
        timeout: 120_000,
      }
    : undefined,
  fullyParallel: false,
  workers: 1,
  reporter: "list",
  use: {
    baseURL: process.env.PLAYWRIGHT_BASE_URL || "http://127.0.0.1:3000",
    trace: "on-first-retry",
    launchOptions: executablePath ? { executablePath } : undefined,
  },
  projects: [
    {
      name: "chromium",
      use: { ...devices["Desktop Chrome"] },
    },
    {
      name: "mobile",
      use: { ...devices["Pixel 5"] },
    },
  ],
});
