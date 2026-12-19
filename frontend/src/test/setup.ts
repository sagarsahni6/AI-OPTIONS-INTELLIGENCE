import "@testing-library/jest-dom/vitest";
import { cleanup } from "@testing-library/react";
import { afterEach } from "vitest";

// Vitest runs without globals here, so testing-library's auto-cleanup
// must be wired explicitly or renders leak between tests.
afterEach(() => {
  cleanup();
});
