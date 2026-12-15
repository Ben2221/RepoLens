/**
 * nginx, API, database and pipeline output are real; the language model is the fake one.
 * Needs the stack of docker-compose.yml, seeded with backend/scripts/seed_demo.py from this repository's backend/app folder.
 */
import { expect, test } from "@playwright/test";

const EMAIL = process.env.E2E_EMAIL ?? "e2e@example.com";
const PASSWORD = process.env.E2E_PASSWORD ?? "correct horse battery";

test("sign in, search, ask, follow a citation, reload, delete", async ({ page }) => {
  const violations: string[] = [];
  page.on("console", (m) => {
    if (m.text().includes("Content Security Policy")) violations.push(m.text());
  });
  const response = await page.goto("/");
  expect(response?.headers()["content-security-policy"]).toContain("default-src 'none'");
  await page.getByLabel("Email").fill(EMAIL);
  await page.getByLabel("Password").fill(PASSWORD);
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("link", { name: "demo/repolens" }).click();

  await page.getByRole("link", { name: "Search", exact: true }).click();
  await page.getByLabel("Search code").fill("CitationFilter");
  await page.getByRole("button", { name: "Search" }).click();
  await page
    .getByRole("link", { name: /rag\/citations\.py:\d+/ })
    .first()
    .click();
  await expect(page.locator("[data-marked]").first()).toBeVisible();

  await page.getByRole("link", { name: "Graph", exact: true }).click();
  await page.getByLabel("Find a function or class").fill("CitationFilter");
  await page.getByRole("button", { name: "Find" }).click();
  await page.getByRole("link", { name: "CitationFilter", exact: true }).click();
  const usedBy = page.getByRole("region", { name: "Used by" });
  await expect(usedBy.getByText("calls it").first()).toBeVisible();

  await page.getByRole("link", { name: "Ask", exact: true }).click();
  const question = "How does CitationFilter handle split markers?";
  await page.getByLabel("Question").fill(question);
  await page.getByRole("button", { name: "Ask", exact: true }).click();
  const sources = page.getByRole("list", { name: "Sources" });
  await expect(sources).toBeVisible({ timeout: 20_000 });
  const cited = await sources.getByRole("button").allTextContents();
  expect(cited.join()).toContain("rag/citations.py");

  await sources.getByRole("button").first().click();
  await expect(page.locator("[data-marked]").first()).toBeInViewport();
  await page.keyboard.press("Escape");

  await page.reload();
  await expect(page.getByRole("heading", { name: question })).toBeVisible();
  await expect(sources.getByRole("button")).toHaveText(cited);

  await page.getByRole("button", { name: "Delete conversation" }).click();
  await page.getByRole("button", { name: "Delete", exact: true }).click();
  await expect(page.getByRole("link", { name: question })).toHaveCount(0);

  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page.getByRole("heading", { name: "Sign in" })).toBeVisible();
  expect(violations).toEqual([]);
});

test("a new account sees no repositories of others", async ({ page }) => {
  await page.goto("/register");
  await page.getByLabel("Email").fill(`new-${Date.now()}@example.com`);
  await page.getByLabel("Password").fill("a long enough password");
  await page.getByRole("button", { name: "Create account" }).click();
  await expect(page.getByText("No repositories yet.")).toBeVisible();
});
