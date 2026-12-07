import { test, expect } from "@playwright/test";

test("管理员生成、关闭和撤销只读令牌", async ({ page }) => {
  let revoked = false;
  await page.route("**/api/**", async (route) => {
    const url = new URL(route.request().url());
    let body: unknown = {};
    if (url.pathname === "/api/auth/me") body = { username: "admin" };
    else if (url.pathname === "/api/auth/csrf")
      body = { header: "X-CSRF-TOKEN", token: "test-csrf" };
    else if (
      url.pathname === "/api/agent-tokens" &&
      route.request().method() === "POST"
    )
      body = { token: "test-only-token" };
    else if (url.pathname.endsWith("/revoke")) {
      revoked = true;
      body = {};
    } else if (url.pathname === "/api/agent-tokens")
      body = [
        {
          id: "test-id",
          name: "研究助手",
          created_at: "2026-10-28T00:00:00Z",
          expires_at: "2099-10-28T00:00:00Z",
          revoked_at: revoked ? "2026-10-28T00:00:00Z" : null,
        },
      ];
    else if (
      url.pathname === "/api/tasks" ||
      url.pathname === "/api/system/audit"
    )
      body = [];
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(body),
    });
  });
  await page.goto("/#/system");
  await expect(page.getByText("Agent 访问令牌")).toBeVisible();
  await page.getByPlaceholder("例如：研究助手").fill("研究助手");
  await page.getByRole("button", { name: "生成令牌" }).click();
  await expect(page.getByLabel("新生成的令牌")).toHaveValue("test-only-token");
  await page.getByRole("button", { name: "已保存，关闭令牌" }).click();
  await expect(page.getByLabel("新生成的令牌")).toHaveCount(0);
  await page.getByRole("button", { name: "撤销", exact: true }).click();
  await page.getByRole("button", { name: "确定" }).click();
  await expect(page.getByText("已撤销", { exact: true })).toBeVisible();
});

test("夜间补跑取消不提交，确认只提交一次并展示真实批次", async ({ page }) => {
  let submissions = 0;
  await page.route("**/api/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    let body: unknown = {};
    if (path === "/api/auth/me") body = { username: "admin" };
    else if (path === "/api/auth/csrf")
      body = { header: "X-CSRF-TOKEN", token: "test-csrf" };
    else if (path === "/api/system/nightly/run") {
      submissions++;
      body = {
        nightly_date: "2026-11-13",
        released: 32,
        tasks: [{ status: "QUEUED", count: 32 }],
      };
    } else if (
      ["/api/tasks", "/api/system/audit", "/api/agent-tokens"].includes(path)
    )
      body = [];
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(body),
    });
  });
  await page.goto("/#/system");
  await page
    .getByRole("button", { name: "补跑最近夜间任务", exact: true })
    .click();
  await page.getByRole("button", { name: "取消", exact: true }).click();
  expect(submissions).toBe(0);
  await page
    .getByRole("button", { name: "补跑最近夜间任务", exact: true })
    .click();
  await page.getByRole("button", { name: "立即补跑", exact: true }).click();
  await expect(page.getByRole("status")).toContainText(
    "2026-11-13 夜间批次已提交",
  );
  expect(submissions).toBe(1);
});
