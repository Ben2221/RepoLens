import { defineConfig, devices } from "@playwright/test";

/**
 * mocked:     the built app against e2e/mock-api.ts. Runs anywhere, covers the cases that
 *             are hard to cause in the real API (slow, stopped and failing answers).
 * full-stack: the running stack of docker-compose.yml, seeded by
 *             backend/scripts/seed_demo.py. Runs in CI.
 */
// Only for webServer below: worker processes load this file too, without these arguments.
const fullStack = process.argv.some((a) => a.includes("full-stack"));
const MOCK_PORT = 8901;
const PORT = 4173;

export default defineConfig({
  testDir: "e2e",
  forbidOnly: Boolean(process.env.CI),
  retries: process.env.CI ? 1 : 0,
  // The mock API has one state for everybody.
  workers: 1,
  reporter: process.env.CI ? [["list"], ["html", { open: "never" }]] : "list",
  use: {
    ...devices["Desktop Chrome"],
    trace: "retain-on-failure",
    // Use an installed browser instead of Playwright's own: PLAYWRIGHT_CHANNEL=chrome
    ...(process.env.PLAYWRIGHT_CHANNEL && { channel: process.env.PLAYWRIGHT_CHANNEL }),
  },
  projects: [
    {
      name: "mocked",
      testMatch: "app.spec.ts",
      use: { baseURL: `http://localhost:${PORT}` },
    },
    {
      name: "full-stack",
      testMatch: "full-stack.spec.ts",
      use: { baseURL: "http://localhost:8080" },
    },
  ],
  webServer: fullStack
    ? []
    : [
        {
          command: "node e2e/mock-api.ts",
          env: { PORT: String(MOCK_PORT) },
          url: `http://localhost:${MOCK_PORT}/health/live`,
        },
        {
          command: `npx vite build && npx vite preview --port ${PORT} --strictPort`,
          env: { REPOLENS_API_URL: `http://localhost:${MOCK_PORT}` },
          url: `http://localhost:${PORT}`,
        },
      ],
});
