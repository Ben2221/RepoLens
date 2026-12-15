import { expect, test, type Page } from "@playwright/test";

const EMAIL = "demo@example.com";
const PASSWORD = "correct horse battery";

test.beforeEach(async ({ request }) => {
  await request.post("/api/v1/test/reset");
});

async function signIn(page: Page) {
  await page.goto("/");
  await page.getByLabel("Email").fill(EMAIL);
  await page.getByLabel("Password").fill(PASSWORD);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("heading", { name: "Repositories" })).toBeVisible();
}
async function openShop(page: Page) {
  await signIn(page);
  await page.getByRole("link", { name: "acme/shop" }).click();
  await expect(page.getByLabel("Question")).toBeVisible();
}
async function askQuestion(page: Page, question: string) {
  await page.getByLabel("Question").fill(question);
  await page.getByLabel("Question").press("Enter");
  await expect(page.getByRole("heading", { name: question })).toBeVisible();
}
const marked = (page: Page) => page.locator("[data-marked]");

test("signing in: errors, return to the requested page, reload, sign out", async ({ page }) => {
  await page.goto("/repositories/unknown/search?q=x");
  await expect(page).toHaveURL("/sign-in");
  await page.getByLabel("Email").fill(EMAIL);
  await page.getByLabel("Password").fill("wrong");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("alert")).toHaveText("Email or password is wrong.");
  await page.getByLabel("Password").fill(PASSWORD);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page).toHaveURL("/repositories/unknown/search?q=x");

  await page.goto("/"); // a full page load: the session comes back from the cookie
  await expect(page.getByRole("heading", { name: "Repositories" })).toBeVisible();
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page.getByRole("heading", { name: "Sign in" })).toBeVisible();
  await page.goto("/");
  await expect(page.getByRole("heading", { name: "Sign in" })).toBeVisible();
});

test("registering signs the new user in", async ({ page }) => {
  await page.goto("/register");
  await page.getByLabel("Email").fill(`new-${Date.now()}@example.com`);
  await page.getByLabel("Password").fill("a long enough password");
  await page.getByRole("button", { name: "Create account" }).click();
  await expect(page.getByRole("heading", { name: "Repositories" })).toBeVisible();
});

test("an expired access token is renewed without the user noticing", async ({ page, request }) => {
  await openShop(page);
  await request.post("/api/v1/test/expire");
  await page.getByRole("link", { name: "Files", exact: true }).click();
  await expect(page.getByRole("link", { name: "README.md" })).toBeVisible();
});

test("adding a repository shows progress, then opens; removing asks first", async ({ page }) => {
  await signIn(page);
  const field = page.getByLabel("Add a GitHub repository");
  await field.fill("not a repo");
  await page.getByRole("button", { name: "Add" }).click();
  await expect(page.getByRole("alert")).toContainText("not a GitHub repository");
  await field.fill("https://github.com/acme/new");
  await page.getByRole("button", { name: "Add" }).click();
  const row = page.getByRole("listitem", { name: "acme/new" });
  await expect(row.getByRole("progressbar")).toBeVisible();
  await expect(row.getByRole("link", { name: "acme/new" })).toBeVisible({ timeout: 15_000 });

  await row.getByRole("button", { name: "Remove" }).click();
  await row.getByRole("button", { name: "Cancel" }).click();
  await row.getByRole("button", { name: "Remove" }).click();
  await row.getByRole("button", { name: "Remove" }).click();
  await expect(row).toHaveCount(0);
});

test("question, streamed answer, citation opens the marked lines", async ({ page }) => {
  await openShop(page);
  await askQuestion(page, "How are passwords stored?");
  const sources = page.getByRole("list", { name: "Sources" });
  await expect(sources.getByRole("button")).toHaveCount(2); // C3 was not cited

  await page.getByRole("button", { name: /^Source C1/ }).click();
  const panel = page.getByRole("complementary", { name: "Source" });
  await expect(panel.getByRole("heading")).toHaveText("app/auth.py");
  await expect(marked(page)).toHaveCount(4);
  await expect(marked(page).first()).toContainText("def hash_password");
  await page.keyboard.press("Escape");
  await expect(panel).toHaveCount(0);

  await page.reload(); // the saved copy looks the same
  await expect(sources.getByRole("button")).toHaveCount(2);
  await page.getByRole("button", { name: /^Source C2/ }).click();
  await panel.getByRole("link", { name: "Open in Files" }).click();
  await expect(page).toHaveURL(/\/files\?path=app%2Fauth.py&version=.*&lines=11-12/);
  await expect(marked(page)).toHaveCount(2);
  await expect(page.getByText("older version")).toHaveCount(0);
});

test("deleting a conversation asks first", async ({ page }) => {
  await openShop(page);
  await askQuestion(page, "How are passwords stored?");
  await expect(page.getByRole("list", { name: "Sources" })).toBeVisible();
  const entry = page.getByRole("link", { name: "How are passwords stored?" });
  await page.getByRole("button", { name: "Delete conversation" }).click();
  await page.getByRole("button", { name: "Cancel" }).click();
  await expect(entry).toBeVisible();
  await page.getByRole("button", { name: "Delete conversation" }).click();
  await page.getByRole("button", { name: "Delete", exact: true }).click();
  await expect(entry).toHaveCount(0);
  await expect(page.getByRole("heading", { name: /What do you want to know/ })).toBeVisible();
});

test("updating reports the changes and marks older conversations", async ({ page }) => {
  await openShop(page);
  await askQuestion(page, "How are passwords stored?");
  await expect(page.getByRole("list", { name: "Sources" })).toBeVisible();
  const notice = page.getByText("The repository was updated after this conversation started.");
  await expect(notice).toHaveCount(0);

  await page.getByRole("link", { name: "RepoLens" }).click();
  const row = page.getByRole("listitem", { name: "acme/shop" });
  await row.getByRole("button", { name: "Update" }).click();
  await expect(row.getByRole("progressbar")).toBeVisible();
  await expect(row.getByText("Last update: 2 changed, 1 added since 3f9c2d1.")).toBeVisible({
    timeout: 15_000,
  });

  await row.getByRole("link", { name: "acme/shop" }).click();
  await page.getByRole("link", { name: "How are passwords stored?" }).click();
  await expect(notice).toBeVisible();
  await page.getByRole("link", { name: "Ask about the current one" }).click();
  await expect(page.getByRole("heading", { name: /What do you want to know/ })).toBeVisible();
});

test("stopping keeps the partial answer", async ({ page }) => {
  await openShop(page);
  await askQuestion(page, "slow question");
  await expect(page.getByText("Passwords are never")).toBeVisible();
  await page.getByRole("button", { name: "Stop" }).click();
  await expect(page.getByText("Stopped before the answer was complete.")).toBeVisible();
  await expect(page.getByText("Passwords are never")).toBeVisible();
  await askQuestion(page, "And again?");
  await expect(page.getByRole("list", { name: "Sources" })).toBeVisible();
});

test("an answer goes on while the user looks at another page", async ({ page }) => {
  await openShop(page);
  await askQuestion(page, "slow question");
  await expect(page.getByText("Passwords are never")).toBeVisible();
  await page.getByRole("link", { name: "Files", exact: true }).click();
  await expect(page.getByRole("link", { name: "README.md" })).toBeVisible();
  await page.goBack();
  await expect(page.getByRole("list", { name: "Sources" })).toBeVisible({ timeout: 20_000 });
});

test("failed and refused answers say so", async ({ page }) => {
  await openShop(page);
  await askQuestion(page, "fail please");
  await expect(page.getByText("The language model is unavailable right now.")).toBeVisible();
  await expect(page.getByText("Passwords are never")).toBeVisible();
  await askQuestion(page, "refuse please");
  await expect(page.getByText("declined to answer")).toBeVisible();
  await expect(page.getByText("Passwords are never")).toHaveCount(1); // only the first one
});

test("an answer cannot load anything from another server", async ({ page }) => {
  const foreign: string[] = [];
  page.on("request", (r) => {
    if (new URL(r.url()).hostname !== "localhost") foreign.push(r.url());
  });
  await openShop(page);
  await askQuestion(page, "attack");
  await expect(page.getByRole("list", { name: "Sources" })).toBeVisible();
  await expect(page.getByRole("article").locator("img")).toHaveCount(0);
  expect(foreign).toEqual([]);
});

test("a growing answer is followed, unless the reader scrolls up", async ({ page }) => {
  await openShop(page);
  await askQuestion(page, "long slow question");
  await expect(page.getByText("Step 40.")).toBeInViewport({ timeout: 20_000 });
  const scroller = page.locator("div.overflow-y-auto", { has: page.getByRole("article") }).last();
  await scroller.hover();
  await page.mouse.wheel(0, -5000);
  await expect(page.getByText("Step 1.", { exact: true })).toBeInViewport();
  await page.waitForTimeout(600); // more text arrives meanwhile
  await expect(page.getByText("Step 1.", { exact: true })).toBeInViewport();
});

test("search: results, link to the lines, filters in the URL, nothing found", async ({ page }) => {
  await openShop(page);
  await page.getByRole("link", { name: "Search", exact: true }).click();
  await page.getByLabel("Search code").fill("password hash");
  await page.getByLabel("Language").selectOption("python");
  await page.getByRole("button", { name: "Search" }).click();
  await expect(page).toHaveURL(/q=password\+hash&language=python/);
  await page.getByRole("link", { name: "app/auth.py:5" }).click();
  await expect(marked(page)).toHaveCount(4);
  await page.goBack();
  await expect(page.getByLabel("Search code")).toHaveValue("password hash");
  await page.getByLabel("Search code").fill("nothing");
  await page.getByRole("button", { name: "Search" }).click();
  await expect(page.getByText("No code matches.")).toBeVisible();
});

test("files: folders, filter, line selection, outline, binary file", async ({ page }) => {
  await page.setViewportSize({ width: 1400, height: 800 });
  await openShop(page);
  await page.getByRole("link", { name: "Files", exact: true }).click();
  await page.getByRole("button", { name: "app" }).click();
  await page.getByRole("link", { name: "orders.py" }).click();
  await page.getByRole("button", { name: "Line 3", exact: true }).click();
  await page.getByRole("button", { name: "Line 5", exact: true }).click({ modifiers: ["Shift"] });
  await expect(page).toHaveURL(/lines=3-5/);
  await expect(marked(page)).toHaveCount(3);

  await page.getByLabel("Filter files").fill("auth");
  await page.getByRole("link", { name: "app/auth.py" }).click();
  await page.getByRole("link", { name: "verify_password" }).click();
  await expect(marked(page).first()).toContainText("def verify_password");

  await page.getByLabel("Filter files").fill("logo");
  await page.getByRole("link", { name: "web/logo.png" }).click();
  await expect(page.getByText("This is a binary file.")).toBeVisible();
});

test("graph: folders, find a symbol, callers, impact, back to the code", async ({ page }) => {
  await openShop(page);
  await page.getByRole("link", { name: "Graph", exact: true }).click();
  await expect(page.getByText("A dashed arrow closes a circle of imports.")).toBeVisible();
  await page.getByRole("link", { name: /^app\/, 2 files, imports core, infra/ }).click();
  await expect(page).toHaveURL(/graph\?in=app/);
  await expect(page.getByRole("link", { name: /^orders.py, imports auth.py/ })).toBeVisible();

  await page.getByLabel("Find a function or class").fill("password");
  await page.getByRole("button", { name: "Find" }).click();
  await page.getByRole("link", { name: "hash_password" }).click();
  const usedBy = page.getByRole("region", { name: "Used by" });
  await expect(usedBy.getByRole("link", { name: "verify_password" })).toBeVisible();
  await expect(usedBy.getByText("likely")).toHaveCount(0);

  const impact = page.getByRole("region", { name: "Impact" });
  await expect(impact.getByText("2 places in 2 files.")).toBeVisible();
  await impact.getByLabel("Include likely links").uncheck();
  await expect(impact.getByText("1 place in 1 file.")).toBeVisible();

  await usedBy.getByRole("link", { name: "verify_password" }).click();
  await expect(usedBy.getByText("Top level of orders.py")).toBeVisible();
  await expect(usedBy.getByText("likely")).toBeVisible();
  await usedBy.getByRole("link", { name: "app/orders.py:40" }).click();
  await expect(marked(page)).toContainText("TOTAL_40");
});

test("the code view leads to the graph", async ({ page }) => {
  await openShop(page);
  const base = page.url().replace(/\/ask$/, "");
  await page.goto(`${base}/files?path=app/auth.py&lines=12`);
  await page.getByRole("link", { name: "Where is verify_password used?" }).click();
  await expect(page.getByRole("heading", { name: "verify_password" })).toBeVisible();
  await page.goto(`${base}/graph?symbol=999`);
  await expect(page.getByRole("alert")).toContainText("not in the current version");
});

test("a link to lines far down scrolls there", async ({ page }) => {
  await openShop(page);
  const base = page.url().replace(/\/ask$/, "");
  await page.goto(`${base}/files?path=app/orders.py&lines=300-310`);
  await expect(page.getByText("TOTAL_300 =")).toBeInViewport();
});

test("works on a phone without sideways scrolling", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 700 });
  await openShop(page);
  const fits = async () =>
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(
      375,
    );
  await askQuestion(page, "How are passwords stored?");
  await expect(page.getByRole("list", { name: "Sources" })).toBeVisible();
  await fits();
  await page.getByRole("button", { name: /^Source C1/ }).click();
  await expect(marked(page).first()).toBeInViewport();
  await page.getByRole("button", { name: "Close" }).click();
  await page.getByRole("link", { name: "Files", exact: true }).click();
  await page.getByRole("link", { name: "README.md" }).click();
  await page.getByRole("link", { name: "All files" }).click();
  await expect(page.getByRole("link", { name: "README.md" })).toBeVisible();
  await fits();
  await page.getByRole("link", { name: "Graph", exact: true }).click();
  await expect(page.getByRole("link", { name: /^app\// })).toBeVisible();
  await fits();
  await page.goto(`${page.url()}?symbol=2`);
  await expect(page.getByText("1 place in 1 file.")).toBeVisible();
  await fits();
});

test("private repositories: link GitHub, add one, lose access by unlinking", async ({ page }) => {
  await signIn(page);
  const add = async () => {
    await page.getByLabel("Add a GitHub repository").fill("acme/private");
    await page.getByRole("button", { name: "Add", exact: true }).click();
  };
  await add();
  await expect(page.getByRole("alert")).toContainText("no repository with that name");

  await page.getByRole("button", { name: "Link GitHub account" }).click();
  await expect(page).toHaveURL("/");
  await expect(page.getByText("Linked to octo-dev on GitHub")).toBeVisible();

  await add();
  const row = page.getByRole("listitem", { name: "acme/private" });
  await expect(row.getByText("Private", { exact: true })).toBeVisible();
  await expect(row.getByRole("link", { name: "acme/private" })).toBeVisible({ timeout: 15_000 });

  await page.getByRole("button", { name: "Unlink" }).click();
  await page.getByRole("button", { name: "Unlink" }).click();
  await expect(row.getByRole("alert")).toContainText("no access to this private repository");
  await expect(row.getByRole("link", { name: "acme/private" })).toHaveCount(0);
});

test("coming back from GitHub without a link: rejected or cancelled", async ({ page }) => {
  await signIn(page);
  await page.goto("/github/callback?code=old&state=mock");
  await expect(page.getByRole("alert")).toContainText("GitHub did not accept the sign-in");
  await page.goto("/github/callback?error=access_denied&state=mock");
  await expect(page.getByText("Your GitHub account was not linked.")).toBeVisible();
  await page.getByRole("link", { name: "Back to your repositories" }).click();
  await expect(page.getByRole("heading", { name: "Repositories" })).toBeVisible();
});
