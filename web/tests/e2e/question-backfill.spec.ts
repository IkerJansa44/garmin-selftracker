import { expect, test } from "@playwright/test";
import type { CheckInEntry, CheckInQuestion } from "../../src/lib/types";

test("stage and save a new question with an offscreen override on iPhone", async ({ page }, testInfo) => {
  const writes: string[] = [];
  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    if (request.method() === "PUT" && /^\/api\/(questions|checkins)/.test(path)) writes.push(path);
  });
  const questions = async (): Promise<CheckInQuestion[]> =>
    (await (await page.request.get("/api/questions")).json()).questions;
  const before = await questions();
  await page.goto("/?view=settings");
  const article = page.getByRole("article").filter({ hasText: "Asked Questions" });
  await expect(article.getByText("Synced with SQLite.")).toBeVisible();
  await article.getByRole("button", { name: "Add", exact: true }).tap();
  const prompt = article.getByLabel("Question prompt");
  await expect(prompt).toHaveValue("New question");
  await prompt.fill("Did I stretch?");
  await article.getByLabel("Input type").selectOption("boolean");
  await prompt.evaluate((element) => element.scrollIntoView({ block: "center" }));
  await page.screenshot({ animations: "disabled", path: testInfo.outputPath("new-question.png") });
  const card = article.getByRole("group", { name: "Historical answers" });
  const enabled = card.getByRole("checkbox");
  await expect(enabled).not.toBeChecked();
  await enabled.check();
  const preset = card.getByRole("combobox", { name: "Range", exact: true });
  await expect(preset).toHaveValue("7");
  await preset.selectOption("all");
  const row = card.getByRole("group", { name: "Previous days" });
  const days = row.getByRole("button");
  await expect(days).toHaveCount(21);
  const fromDate = (await days.first().getAttribute("aria-label"))!.split(",")[0];
  const toDate = (await days.last().getAttribute("aria-label"))!.split(",")[0];
  const history = async () => (await page.request.get("/api/checkins", {
    params: { fromDate, toDate },
  })).json();
  const initial = await history();
  expect(initial.drafts).toHaveLength(1);
  const apply = card.getByRole("button", { name: "Apply answer" });
  const save = article.getByRole("button", { name: "Save", exact: true });
  await expect(apply).toBeDisabled();
  await expect(save).toBeDisabled();
  await card.getByRole("button", { name: "No", exact: true }).tap();
  await card.evaluate((element) => element.scrollIntoView({ block: "center" }));
  await page.screenshot({ animations: "disabled", path: testInfo.outputPath("editor.png") });

  const viewport = page.viewportSize()!;
  for (const width of [320, 375, viewport.width]) {
    await page.setViewportSize({ width, height: viewport.height });
    const layout = await row.evaluate((element) => {
      const parent = element.closest('[aria-label="Historical answers"]')!;
      const style = getComputedStyle(parent);
      const usable = parent.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
      const buttons = Array.from(element.children, (button) => button.getBoundingClientRect());
      return {
        gap: Math.abs(usable - element.clientWidth),
        overflow: document.documentElement.scrollWidth - window.innerWidth,
        right: parent.getBoundingClientRect().right,
        rows: new Set(buttons.map(({ top }) => top)).size,
        touch: buttons.every(({ height, width }) => height >= 44 && width >= 44),
        offscreen: buttons.at(-1)!.left > element.getBoundingClientRect().right,
      };
    });
    expect(layout.gap).toBeLessThanOrEqual(1);
    expect(layout.overflow).toBeLessThanOrEqual(0);
    expect(layout.right).toBeLessThanOrEqual(width);
    expect(layout.rows).toBe(1);
    expect(layout.touch).toBe(true);
    expect(layout.offscreen).toBe(true);
  }

  const scrollbar = card.getByRole("slider", { name: "Scroll previous days" });
  if (await row.evaluate((element) => element.offsetHeight === element.clientHeight)) {
    await expect(scrollbar).toBeVisible();
    await scrollbar.press("End");
  } else {
    await row.evaluate((element) => element.scrollBy({ left: element.scrollWidth }));
  }
  await expect.poll(() => row.evaluate((element) => element.scrollLeft)).toBeGreaterThan(0);
  await expect(days.last()).toBeInViewport();
  await days.last().tap();
  const dayEditor = card.getByRole("group", { name: "Day answer" });
  const yes = dayEditor.getByRole("button", { name: "Yes" });
  await yes.tap();
  await expect(yes).toHaveAttribute("aria-pressed", "true");
  await expect(days.last()).toHaveAccessibleName(`${toDate}, Yes, override`);
  await card.evaluate((element) => element.scrollIntoView({ block: "center" }));
  await page.screenshot({ animations: "disabled", path: testInfo.outputPath("override.png") });
  await apply.tap();
  await expect(save).toBeEnabled();
  await expect(card.getByText("21 days ready to save.")).toBeVisible();
  await card.evaluate((element) => element.scrollIntoView({ block: "center" }));
  await page.screenshot({ animations: "disabled", path: testInfo.outputPath("ready-to-save.png") });
  await save.evaluate((element) => element.scrollIntoView({ block: "end" }));
  const nav = page.getByRole("navigation", { name: "Primary navigation" });
  const saveRect = (await save.boundingBox())!;
  expect(saveRect.y + saveRect.height).toBeLessThanOrEqual((await nav.boundingBox())!.y);
  expect(writes).toEqual([]);
  expect(await questions()).toEqual(before);
  expect(await history()).toEqual(initial);

  await save.tap();
  const message = article.getByText("Backfilled 21 previous days.");
  await expect(message).toBeVisible();
  expect(writes).toEqual(["/api/questions"]);
  const added = (await questions()).find((question) => question.prompt === "Did I stretch?")!;
  const saved = await history();
  expect(saved.drafts).toEqual(initial.drafts);
  expect(saved.entries).toHaveLength(21);
  for (const entry of saved.entries as CheckInEntry[]) {
    expect(entry.answers[added.id]).toBe(entry.date === toDate);
    if (entry.date === initial.entries[0].date) {
      expect(entry.completedAt).toBe(initial.entries[0].completedAt);
      expect(entry.answers.journal).toBe("Synthetic entry");
    }
  }
  await message.evaluate((element) => element.scrollIntoView({ block: "center" }));
  await page.screenshot({ animations: "disabled", path: testInfo.outputPath("saved.png") });
});
