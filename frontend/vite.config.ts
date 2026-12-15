import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

// The API is reached through the same origin in development and production, so
// the SameSite=Strict refresh cookie works and no CORS request is ever made.
const api = process.env.REPOLENS_API_URL ?? "http://localhost:8000";
const proxy = { "/api": { target: api } };

export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: { proxy },
  preview: { proxy },
  build: {
    // Inlined data: fonts would need a weaker Content-Security-Policy.
    assetsInlineLimit: 0,
  },
  test: {
    environment: "jsdom",
    include: ["src/**/*.test.{ts,tsx}"],
    setupFiles: ["src/test-setup.ts"],
    restoreMocks: true,
    unstubGlobals: true,
  },
});
