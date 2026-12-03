import { expect, test } from "@playwright/test";

import { mockLangGraphAPI } from "./utils/mock-api";

test("homepage shows Haineng links, model usage and contact details", async ({
  page,
}) => {
  mockLangGraphAPI(page);
  await page.route("**/api/home/statistics", (route) =>
    route.fulfill({
      contentType: "application/json",
      body: JSON.stringify({ todayUsers: 2, todayTasks: 4 }),
    }),
  );
  await page.route("**/integrations/haineng/model-call-count", (route) =>
    route.fulfill({
      contentType: "application/json",
      body: JSON.stringify({
        todayModelCallCount: 12,
        totalModelCallCount: 1234,
      }),
    }),
  );

  await page.goto("/workspace/chats/new");

  await expect(page.locator(".cnooc-haineng-portal-link")).toHaveAttribute(
    "href",
    "https://ai.cnooc.com.cn/",
  );
  await expect(page.locator(".cnooc-home-usage")).toContainText("1,234");
  await expect(page.locator(".cnooc-home-usage")).toContainText("12");
  await expect(page.locator(".cnooc-home-usage > span")).toHaveCount(4);
  await expect(page.locator(".cnooc-home-usage")).toContainText(
    /今日用户|Today's users/,
  );
  await expect(page.locator(".cnooc-home-usage")).toContainText(
    /今日任务数|Today's tasks/,
  );

  await page.locator(".cnooc-home-contact button").hover();
  await expect
    .poll(() =>
      page
        .locator(".cnooc-home-footer")
        .evaluate((footer) => Number(getComputedStyle(footer).zIndex)),
    )
    .toBeGreaterThan(30);
  const contactServices = page.locator(".cnooc-home-contact-service");
  const agentContact = contactServices.filter({
    hasText: /通用智能体|General-purpose agent/,
  });
  const platformContact = contactServices.filter({
    hasText: /人工智能平台|AI platform/,
  });
  await expect(contactServices).toHaveCount(2);
  await expect(agentContact).toHaveCSS("border-top-width", "1px");
  await expect(agentContact.locator("dd")).toHaveCSS("display", "flex");
  await expect(
    agentContact.getByRole("link", { name: "sh_tyznt@cnooc.com.cn" }),
  ).toHaveAttribute("href", "mailto:sh_tyznt@cnooc.com.cn");
  await expect(
    agentContact.getByRole("link", { name: "010-84521331" }),
  ).toHaveAttribute("href", "tel:01084521331");
  await expect(
    platformContact.getByRole("link", { name: "sh_ai@cnooc.com.cn" }),
  ).toHaveAttribute("href", "mailto:sh_ai@cnooc.com.cn");
  await expect(
    platformContact.getByRole("link", { name: "010-84521314" }),
  ).toHaveAttribute("href", "tel:01084521314");
  await expect(
    page.getByRole("link", { name: "13520340738", exact: true }),
  ).toHaveCount(0);
  await expect(page.getByText("8:30 ～ 17:30")).toBeVisible();
  await expect(
    page.locator(".cnooc-home-contact-card-header a"),
  ).toHaveAttribute("href", /mailto:sh_tyznt@cnooc\.com\.cn\?subject=/);
  await expect(page.locator(".cnooc-home-support-qr img")).toBeVisible();
  await page.mouse.move(0, 0);
  await expect(page.locator(".cnooc-home-contact-card")).toBeHidden();
  await page.locator(".cnooc-home-contact button").click();
  await page.mouse.move(0, 0);
  await expect(page.locator(".cnooc-home-contact-card")).toBeHidden();

  const agentSquare = page.getByRole("link", {
    name: /智能体广场|Agent Square/,
  });
  await expect(agentSquare).toBeVisible();
  await expect(agentSquare.locator(":scope > span:last-child")).toBeVisible();
  await expect(
    agentSquare.locator(".cnooc-sidebar-icon-tile svg"),
  ).toBeVisible();
  if (await page.locator('[data-collapsible="icon"]').count()) {
    const icon = await agentSquare
      .locator(".cnooc-sidebar-icon-tile svg")
      .boundingBox();
    const label = await agentSquare
      .locator(":scope > span:last-child")
      .boundingBox();
    expect(icon).not.toBeNull();
    expect(label).not.toBeNull();
    expect(icon!.y).toBeLessThan(label!.y);
  }
  await expect(agentSquare).toHaveAttribute(
    "href",
    "https://ai.cnooc.com.cn/#/inferencePlatform/hyAppSquare",
  );

  await page.setViewportSize({ width: 800, height: 640 });
  await page.locator(".cnooc-home-contact button").hover();
  const narrowCard = page.locator(".cnooc-home-contact-card");
  await expect(narrowCard).toBeVisible();
  const narrowLayout = await narrowCard.evaluate((card) => {
    const { left, right } = card.getBoundingClientRect();
    return {
      left,
      right,
      viewportWidth: document.documentElement.clientWidth,
      contentWidth: card.clientWidth,
      scrollWidth: card.scrollWidth,
    };
  });
  expect(narrowLayout.left).toBeGreaterThanOrEqual(0);
  expect(narrowLayout.right).toBeLessThanOrEqual(narrowLayout.viewportWidth);
  expect(narrowLayout.scrollWidth).toBe(narrowLayout.contentWidth);
});
