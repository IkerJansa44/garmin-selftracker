import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const api = vi.hoisted(() => ({
  fetchMonthlyReportSettings: vi.fn(),
  fetchMonthlyReportStatus: vi.fn(),
  generateMonthlyReport: vi.fn(),
  saveMonthlyReportSettings: vi.fn(),
}));
vi.mock("../../src/lib/api", () => api);

import { MonthlyReportSettings } from "../../src/features/reports/MonthlyReportSettings";

const status = {
  report: {
    month: "2026-09", analysisSource: "deterministic", generatedAt: "2026-10-01T05:00:00Z",
    emailedAt: null, warnings: ["Codex unavailable: Codex needs an update."],
    downloadUrl: "/api/monthly-reports/2026-09/pdf",
  },
  job: { running: false, runningMonth: null, lastError: null },
  codex: { available: true, authenticated: true, detail: "Connected" },
};

beforeEach(() => {
  vi.resetAllMocks();
  api.fetchMonthlyReportSettings.mockResolvedValue({ enabled: false, sendAfter: "07:00" });
  api.fetchMonthlyReportStatus.mockResolvedValue(status);
  api.generateMonthlyReport.mockResolvedValue({});
});
afterEach(() => vi.useRealTimers());

it("keeps saved warnings separate from current status and regenerates their month without email", async () => {
  render(<MonthlyReportSettings />);
  await screen.findByText("Saved warnings for 2026-09");
  expect(screen.getByRole("status")).not.toHaveTextContent("Codex unavailable");
  expect(screen.getByText("Codex connected")).toBeInTheDocument();
  expect(screen.getByText(/They do not describe the current connection/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Regenerate 2026-09 PDF" }));
  await waitFor(() => expect(api.generateMonthlyReport).toHaveBeenCalledWith("2026-09", false));
});

it("disables generation while its request is pending and shows request failures", async () => {
  let rejectRequest!: (error: Error) => void;
  api.generateMonthlyReport.mockReturnValue(new Promise((_, reject) => { rejectRequest = reject; }));
  render(<MonthlyReportSettings />);
  await screen.findByText("Saved warnings for 2026-09");
  fireEvent.click(screen.getByRole("button", { name: "Generate PDF" }));
  expect(screen.getByRole("button", { name: "Generate PDF" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Generate & email" })).toBeDisabled();
  await act(async () => rejectRequest(new Error("Network unavailable")));
  expect(screen.getByRole("alert")).toHaveTextContent("Network unavailable");
  expect(screen.getByRole("button", { name: "Generate PDF" })).toBeEnabled();
});

it("recovers from a failed progress poll without losing the running job", async () => {
  vi.useFakeTimers();
  const running = { ...status, job: { ...status.job, running: true, runningMonth: "2026-09" } };
  api.fetchMonthlyReportStatus.mockResolvedValue(running);
  render(<MonthlyReportSettings />);
  await act(async () => {});
  api.fetchMonthlyReportStatus.mockRejectedValueOnce(new Error("offline"));
  await act(async () => { await vi.advanceTimersByTimeAsync(2500); });
  expect(screen.getByRole("alert")).toHaveTextContent(/retrying automatically/i);
  expect(screen.getByRole("button", { name: "Generate PDF" })).toBeDisabled();
  await act(async () => { await vi.advanceTimersByTimeAsync(2500); });
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("keeps polling after a failed first status check without resubmitting generation", async () => {
  const ready = { job: { running: false, lastError: null }, codex: { authenticated: true } };
  api.fetchMonthlyReportSettings.mockResolvedValue({ enabled: false, sendAfter: "07:00" });
  api.fetchMonthlyReportStatus
    .mockResolvedValueOnce(ready)
    .mockRejectedValueOnce(new Error("network unavailable"))
    .mockResolvedValue({ ...ready, job: { ...ready.job, running: true, runningMonth: "2026-11" } });
  api.generateMonthlyReport.mockResolvedValue({ status: "started" });

  render(<MonthlyReportSettings />);
  const button = screen.getByRole("button", { name: "Generate PDF" });
  await waitFor(() => expect(button).toBeEnabled());
  fireEvent.click(button);

  expect(await screen.findByRole("alert")).toHaveTextContent(/retrying automatically/i);
  expect(button).toBeDisabled();
  expect(await screen.findByText(/Generating 2026-11/, {}, { timeout: 4000 })).toBeVisible();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(api.generateMonthlyReport).toHaveBeenCalledTimes(1);
  expect(api.generateMonthlyReport).toHaveBeenCalledWith(expect.any(String), false);
});
