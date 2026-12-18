import { type ReactNode } from "react";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { generateMockRecords } from "../src/lib/mockData";
import { type CheckInQuestion } from "../src/lib/types";
import type { CorrelationNotification } from "../src/lib/api";

const api = vi.hoisted(() => ({
  deletePushSubscription: vi.fn(),
  dismissCorrelationNotifications: vi.fn(),
  fetchCheckinReminderSettings: vi.fn(),
  fetchCheckIns: vi.fn(),
  fetchCorrelationValues: vi.fn(),
  fetchDashboardData: vi.fn(),
  fetchDashboardPlotSettings: vi.fn(),
  fetchDerivedPredictors: vi.fn(),
  fetchMonthlyReportSettings: vi.fn(),
  fetchMonthlyReportStatus: vi.fn(),
  fetchNotificationPreferences: vi.fn(),
  fetchQuestionSettings: vi.fn(),
  fetchWebPushPublicKey: vi.fn(),
  saveCheckIn: vi.fn(),
  saveCheckInDraft: vi.fn(),
  saveCheckinReminderSettings: vi.fn(),
  saveDashboardPlotSettings: vi.fn(),
  saveDerivedPredictors: vi.fn(),
  saveNotificationPreferences: vi.fn(),
  saveQuestionSettings: vi.fn(),
  savePushSubscription: vi.fn(),
  startDateRangeImport: vi.fn(),
}));

vi.mock("../src/lib/api", () => api);
vi.mock("gsap", () => ({
  gsap: {
    context: (callback: () => void) => {
      callback();
      return { revert: vi.fn() };
    },
    from: vi.fn(),
    registerPlugin: vi.fn(),
    to: vi.fn(),
  },
}));
vi.mock("gsap/ScrollTrigger", () => ({ ScrollTrigger: {} }));
vi.mock("recharts", () => {
  const Chart = ({ children }: { children?: ReactNode }) => <div>{children}</div>;
  return {
    CartesianGrid: Chart,
    ComposedChart: Chart,
    Line: Chart,
    LineChart: Chart,
    ReferenceLine: Chart,
    ResponsiveContainer: Chart,
    Scatter: Chart,
    ScatterChart: Chart,
    Tooltip: Chart,
    XAxis: Chart,
    YAxis: Chart,
  };
});

import App from "../src/App";

const JOURNAL_QUESTION: CheckInQuestion = {
  id: "journal",
  section: "General",
  prompt: "Journal",
  inputType: "text",
  analysisMode: "predictor_next_day",
  defaultIncluded: true,
};
const REMINDER_SETTINGS = {
  enabled: false,
  notifyAfter: "21:00",
  emailBody: "Reminder at 21:00",
};
const RECOVERY_PLOT = {
  id: "recovery-plot",
  key: "metric:recoveryIndex",
  direction: "higher" as const,
  aggregation: "daily" as const,
  rolling: false,
  reduceMethod: "mean" as const,
  chartStyle: "line" as const,
};
const CORRELATION_NOTIFICATIONS: CorrelationNotification[] = [
  { predictor: "garmin:steps", predictorLabel: "Steps", outcome: "metric:restingHr", outcomeLabel: "Resting HR" },
  { predictor: "garmin:sleepSeconds", predictorLabel: "Sleep Duration", outcome: "metric:sleepScore", outcomeLabel: "Sleep Score" },
  { predictor: "garmin:stressAvg", predictorLabel: "Stress Avg", outcome: "metric:restingHr", outcomeLabel: "Resting HR" },
].map((pair) => ({
  ...pair,
  id: `${pair.predictor}__${pair.outcome}`,
  key: `${pair.predictor}__${pair.outcome}`,
  sampleCount: 31,
  correlation: 0.42,
  qValue: 0.02,
  createdAt: "2026-10-31T06:00:00Z",
}));

function setView(view: "checkin" | "dashboard" | "lab" | "settings") {
  window.history.replaceState(null, "", `/?view=${view}`);
}

function mockInitialLoads({
  drafts = [],
  entries = [],
  plots = [RECOVERY_PLOT],
  notifications = [],
}: {
  drafts?: Array<{ date: string; answers: Record<string, string>; updatedAt: string }>;
  entries?: Array<{ date: string; answers: Record<string, string>; completedAt: string }>;
  plots?: typeof RECOVERY_PLOT[];
  notifications?: CorrelationNotification[];
} = {}) {
  const dashboard = {
    records: generateMockRecords(2),
    importStatus: { state: "ok", lastImportAt: null, message: "Ready", errorDetail: null },
    notifications: { correlations: [...notifications] },
    meta: { source: "test", days: 2, availableDays: 2, firstTrackedDate: shiftIsoDate(todayIso(), -15) },
    hrZoneBounds: null,
  };
  api.fetchDashboardData.mockResolvedValue(dashboard);
  api.dismissCorrelationNotifications.mockImplementation(async (ids: string[]) => {
    dashboard.notifications.correlations = dashboard.notifications.correlations.filter(
      (notification) => !ids.includes(notification.id),
    );
    return { correlations: dashboard.notifications.correlations };
  });
  api.fetchCheckIns.mockImplementation(
    () => new Promise((resolve) => window.setTimeout(() => resolve({ entries, drafts }), 0)),
  );
  api.fetchCorrelationValues.mockResolvedValue({ values: [] });
  api.fetchQuestionSettings.mockResolvedValue({ questions: [JOURNAL_QUESTION] });
  api.fetchDerivedPredictors.mockResolvedValue({ definitions: [] });
  api.fetchMonthlyReportSettings.mockResolvedValue({ enabled: false, sendAfter: "07:00" });
  api.fetchMonthlyReportStatus.mockResolvedValue({ job: {}, codex: {}, report: null });
  api.fetchNotificationPreferences.mockResolvedValue({ email: true, iphone: false });
  api.fetchCheckinReminderSettings.mockResolvedValue(REMINDER_SETTINGS);
  api.fetchDashboardPlotSettings.mockImplementation(
    () => new Promise((resolve) => window.setTimeout(() => resolve({ plots }), 0)),
  );
  api.saveCheckInDraft.mockImplementation(async (date, answers) => ({
    draft: { date, answers, updatedAt: `${date}T12:00:00Z` },
  }));
  api.saveCheckinReminderSettings.mockImplementation(async (settings) => settings);
  api.saveDashboardPlotSettings.mockImplementation(async (plots) => ({ plots }));
  api.saveNotificationPreferences.mockImplementation(async (preferences) => preferences);
  api.saveQuestionSettings.mockImplementation(async (questions) => ({ questions }));
}

function todayIso() {
  const date = new Date();
  const offset = date.getTimezoneOffset() * 60_000;
  return new Date(date.getTime() - offset).toISOString().slice(0, 10);
}

function shiftIsoDate(isoDate: string, days: number) {
  const date = new Date(`${isoDate}T12:00:00`);
  date.setDate(date.getDate() + days);
  const offset = date.getTimezoneOffset() * 60_000;
  return new Date(date.getTime() - offset).toISOString().slice(0, 10);
}

describe("App persistence workflows", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.localStorage.clear();
    mockInitialLoads();
  });

  it("shows two correlation tabs with short help and opens Explore Together", async () => {
    setView("lab");
    const user = userEvent.setup();
    render(<App />);

    expect(await screen.findByRole("tab", { name: "Top Correlations" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getAllByRole("tab")).toHaveLength(2);
    await user.hover(screen.getByRole("button", { name: "About Top Correlations" }));
    expect(screen.getByRole("tooltip")).toHaveTextContent("Browse the strongest predictor–target links.");
    await user.hover(screen.getByRole("button", { name: "About Explore Together" }));
    expect(screen.getByRole("tooltip")).toHaveTextContent("See how two predictors relate to a target, separately and together.");
    await user.click(screen.getByRole("tab", { name: "Explore Together" }));

    expect(screen.getByRole("combobox", { name: "Predictor A" })).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Predictor B" })).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Target" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Individual relationships" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Interaction" })).toBeInTheDocument();
  });

  it("shows one count-only banner and keeps the queue unread when it is dismissed", async () => {
    setView("dashboard");
    mockInitialLoads({ notifications: CORRELATION_NOTIFICATIONS });
    const user = userEvent.setup();
    render(<App />);

    const banner = await screen.findByRole("status", { name: "New correlation notification" });
    expect(banner).toHaveTextContent("3 new correlations");
    expect(within(banner).queryByText(/Resting HR/)).not.toBeInTheDocument();
    await user.click(within(banner).getByRole("button", { name: "Dismiss correlation banner" }));
    expect(screen.queryByRole("status", { name: "New correlation notification" })).not.toBeInTheDocument();
    expect(api.dismissCorrelationNotifications).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Correlation", exact: true }));
    const inbox = screen.getByRole("region", { name: "New correlations" });
    const toggle = within(inbox).getByRole("button", { name: /3 new correlations/ });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    await user.click(toggle);
    expect(within(inbox).getAllByRole("button", { name: /^Review / })).toHaveLength(3);
    expect(api.dismissCorrelationNotifications).not.toHaveBeenCalled();
  });

  it("opens the compact queue from View and removes only each reviewed correlation", async () => {
    setView("dashboard");
    mockInitialLoads({ notifications: CORRELATION_NOTIFICATIONS });
    const user = userEvent.setup();
    render(<App />);
    const banner = await screen.findByRole("status", { name: "New correlation notification" });
    await user.click(within(banner).getByRole("button", { name: "View" }));

    expect(screen.getByRole("button", { name: "Correlation", exact: true })).toHaveClass("bg-accent");
    expect(api.dismissCorrelationNotifications).not.toHaveBeenCalled();
    for (const [index, notification] of CORRELATION_NOTIFICATIONS.entries()) {
      await user.click(screen.getByRole("button", { name: new RegExp(`${3 - index} new correlation`) }));
      await user.click(screen.getByRole("button", { name: `Review ${notification.predictorLabel} vs ${notification.outcomeLabel}` }));
      await waitFor(() => expect(api.dismissCorrelationNotifications).toHaveBeenLastCalledWith([notification.id]));
      expect(new URLSearchParams(window.location.search).get("predictor")).toBe(notification.predictor);
      expect(new URLSearchParams(window.location.search).get("outcome")).toBe(notification.outcome);
      expect(screen.getByRole("heading", { name: "Selected correlation" })).toBeInTheDocument();
    }
    expect(screen.queryByRole("region", { name: "New correlations" })).not.toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Top Correlations" })).toBeInTheDocument();
  });

  it("restores unread correlations from SQLite after reopening the app", async () => {
    setView("lab");
    mockInitialLoads({ notifications: CORRELATION_NOTIFICATIONS });
    const user = userEvent.setup();
    const app = render(<App />);
    await user.click(await screen.findByRole("button", { name: /3 new correlations/ }));
    await user.click(screen.getByRole("button", { name: "Review Steps vs Resting HR" }));
    await waitFor(() => expect(api.dismissCorrelationNotifications).toHaveBeenCalledOnce());
    app.unmount();
    render(<App />);
    await user.click(await screen.findByRole("button", { name: /2 new correlations/ }));
    expect(screen.queryByRole("button", { name: "Review Steps vs Resting HR" })).not.toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: /^Review / })).toHaveLength(2);
  });

  it("restores an item to the queue when marking it viewed fails", async () => {
    setView("lab");
    mockInitialLoads({ notifications: [CORRELATION_NOTIFICATIONS[0]] });
    api.dismissCorrelationNotifications.mockRejectedValueOnce(new Error("Offline"));
    const user = userEvent.setup();
    render(<App />);
    const scrollIntoView = vi.fn();
    Object.defineProperty(
      screen.getByRole("heading", { name: "Selected correlation" }).closest("article"),
      "scrollIntoView",
      { value: scrollIntoView },
    );
    await user.click(await screen.findByRole("button", { name: /1 new correlation/ }));
    await user.click(screen.getByRole("button", { name: "Review Steps vs Resting HR" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("still in your queue");
    expect(scrollIntoView).toHaveBeenCalledOnce();
    await user.click(screen.getByRole("button", { name: /1 new correlation/ }));
    await user.click(screen.getByRole("button", { name: "Review Steps vs Resting HR" }));
    await waitFor(() => expect(api.dismissCorrelationNotifications).toHaveBeenCalledTimes(2));
    expect(scrollIntoView).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "New correlations" })).not.toBeInTheDocument();
  });

  it("keeps a dismissed banner hidden on refresh and shows a new batch", async () => {
    setView("dashboard");
    mockInitialLoads({ notifications: [CORRELATION_NOTIFICATIONS[0]] });
    vi.useFakeTimers();
    const app = render(<App />);
    try {
      await act(async () => { await vi.advanceTimersByTimeAsync(1); });
      fireEvent.click(screen.getByRole("button", { name: "Dismiss correlation banner" }));
      await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
      expect(screen.queryByRole("status", { name: "New correlation notification" })).not.toBeInTheDocument();
      mockInitialLoads({ notifications: CORRELATION_NOTIFICATIONS });
      await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
      expect(screen.getByRole("status", { name: "New correlation notification" })).toHaveTextContent("3 new correlations");
    } finally {
      app.unmount();
      vi.useRealTimers();
    }
  });

  it("moves a notification with the finger and swipes it away without opening it or changing tabs", async () => {
    setView("lab");
    mockInitialLoads({ notifications: CORRELATION_NOTIFICATIONS });
    const user = userEvent.setup();
    render(<App />);
    await user.click(await screen.findByRole("button", { name: /3 new correlations/ }));
    const card = screen.getByRole("button", { name: "Review Sleep Duration vs Sleep Score" });
    Object.defineProperty(card, "clientWidth", { value: 300 });
    fireEvent.touchStart(card, { touches: [{ clientX: 260, clientY: 200 }] });
    fireEvent.pointerDown(card, { pointerId: 1, pointerType: "touch", clientX: 260, clientY: 200 });
    fireEvent.pointerMove(card, { pointerId: 1, pointerType: "touch", clientX: 180, clientY: 202 });
    expect(card).toHaveStyle({ transform: "translate3d(-80px, 0, 0)" });
    expect(api.dismissCorrelationNotifications).not.toHaveBeenCalled();
    fireEvent.pointerUp(card, { pointerId: 1, pointerType: "touch", clientX: 160, clientY: 202 });
    fireEvent.touchEnd(card, { changedTouches: [{ clientX: 160, clientY: 202 }] });
    await waitFor(() => expect(api.dismissCorrelationNotifications).toHaveBeenCalledWith([CORRELATION_NOTIFICATIONS[1].id]));
    expect(screen.getByRole("button", { name: /2 new correlations/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Correlation", exact: true })).toHaveClass("bg-accent");
    expect(new URLSearchParams(window.location.search).get("outcome")).toBe("metric:restingHr");
  });

  it("keeps a notification for short, vertical, rightward, and canceled swipes", async () => {
    setView("lab");
    mockInitialLoads({ notifications: CORRELATION_NOTIFICATIONS });
    const user = userEvent.setup();
    render(<App />);
    await user.click(await screen.findByRole("button", { name: /3 new correlations/ }));
    const card = screen.getByRole("button", { name: "Review Steps vs Resting HR" });
    Object.defineProperty(card, "clientWidth", { value: 300 });
    for (const [x, y, canceled] of [[250, 200, false], [200, 300, false], [290, 200, false], [100, 200, true]] as const) {
      fireEvent.pointerDown(card, { pointerId: 1, pointerType: "touch", clientX: 260, clientY: 200 });
      fireEvent.pointerMove(card, { pointerId: 1, pointerType: "touch", clientX: x, clientY: y });
      if (canceled) {
        fireEvent.pointerCancel(card, { pointerId: 1, pointerType: "touch", clientX: x, clientY: y });
      } else {
        fireEvent.pointerUp(card, { pointerId: 1, pointerType: "touch", clientX: x, clientY: y });
      }
    }
    expect(card).toHaveStyle({ transform: "translate3d(0px, 0, 0)" });
    expect(api.dismissCorrelationNotifications).not.toHaveBeenCalled();
    fireEvent.click(card);
    expect(api.dismissCorrelationNotifications).not.toHaveBeenCalled();
    fireEvent.keyDown(card, { key: "Delete" });
    await waitFor(() => expect(api.dismissCorrelationNotifications).toHaveBeenCalledWith([CORRELATION_NOTIFICATIONS[0].id]));
  });

  it("clears the entire queue with its cross and keeps it cleared after a reload", async () => {
    setView("lab");
    mockInitialLoads({ notifications: CORRELATION_NOTIFICATIONS });
    const user = userEvent.setup();
    const app = render(<App />);
    await user.click(await screen.findByRole("button", { name: "Clear all new correlations" }));
    await waitFor(() => expect(api.dismissCorrelationNotifications).toHaveBeenCalledWith(CORRELATION_NOTIFICATIONS.map((notification) => notification.id)));
    expect(screen.queryByRole("region", { name: "New correlations" })).not.toBeInTheDocument();
    app.unmount();
    render(<App />);
    await screen.findByRole("heading", { name: "Correlation Lab" });
    expect(screen.queryByRole("region", { name: "New correlations" })).not.toBeInTheDocument();
    expect(new URLSearchParams(window.location.search).get("outcome")).toBe("metric:restingHr");
  });

  it("restores every notification if clearing the queue fails", async () => {
    setView("lab");
    mockInitialLoads({ notifications: CORRELATION_NOTIFICATIONS });
    api.dismissCorrelationNotifications.mockRejectedValueOnce(new Error("Offline"));
    const user = userEvent.setup();
    render(<App />);
    await user.click(await screen.findByRole("button", { name: "Clear all new correlations" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("still in your queue");
    await user.click(screen.getByRole("button", { name: /3 new correlations/ }));
    expect(screen.getAllByRole("button", { name: /^Review / })).toHaveLength(3);
  });

  it("opens one import flow with the current two-day range selected", async () => {
    const user = userEvent.setup();
    const today = todayIso();
    const yesterday = shiftIsoDate(today, -1);
    api.startDateRangeImport.mockResolvedValue({
      status: "accepted",
      mode: "range",
      fromDate: yesterday,
      toDate: today,
      days: 2,
    });

    render(<App />);
    await user.click(await screen.findByRole("button", { name: "Import" }));

    expect(screen.getByRole("heading", { name: "Import Garmin Data" })).toBeInTheDocument();
    expect(screen.getByLabelText("From date")).toHaveValue(yesterday);
    expect(screen.getByLabelText("To date")).toHaveValue(today);
    expect(screen.queryByRole("button", { name: /refresh/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /files/i })).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Start import" }));
    expect(api.startDateRangeImport).toHaveBeenCalledWith(yesterday, today);
  });

  it("saves the actual check-in form and turns its panel green", async () => {
    setView("checkin");
    const user = userEvent.setup();
    const date = todayIso();
    api.saveCheckIn.mockImplementation(async (_date, answers) => ({
      entry: { date, answers, completedAt: `${date}T12:00:00Z` },
    }));

    render(<App />);
    const journal = await screen.findByPlaceholderText("Optional note");
    const panel = screen.getByRole("heading", { name: "Daily Check-In" }).closest("article");
    await user.type(journal, "Good recovery day");
    await user.click(screen.getByRole("button", { name: "Save Check-In" }));

    await screen.findByText(/Saved check-in for/);
    expect(api.saveCheckIn).toHaveBeenCalledWith(
      date,
      expect.objectContaining({ journal: "Good recovery day" }),
    );
    expect(panel).toHaveStyle({ backgroundColor: "#edf5ef" });
  });

  it("keeps answers and the unsaved appearance when saving fails", async () => {
    setView("checkin");
    const user = userEvent.setup();
    api.saveCheckIn.mockRejectedValue(new Error("database unavailable"));

    render(<App />);
    const journal = await screen.findByPlaceholderText("Optional note");
    const panel = screen.getByRole("heading", { name: "Daily Check-In" }).closest("article");
    await user.type(journal, "Keep this answer");
    await user.click(screen.getByRole("button", { name: "Save Check-In" }));

    await screen.findByText(/SQLite sync failed: database unavailable/);
    expect(journal).toHaveValue("Keep this answer");
    expect(panel).not.toHaveStyle({ backgroundColor: "#edf5ef" });
  });

  it("restores a SQLite draft and clears its draft status after final save", async () => {
    setView("checkin");
    const user = userEvent.setup();
    const date = todayIso();
    mockInitialLoads({
      drafts: [{ date, answers: { journal: "Recovered draft" }, updatedAt: `${date}T11:00:00Z` }],
    });
    api.saveCheckIn.mockResolvedValue({
      entry: { date, answers: { journal: "Recovered draft" }, completedAt: `${date}T12:00:00Z` },
    });

    render(<App />);
    const journal = await screen.findByPlaceholderText("Optional note");
    await waitFor(() => expect(journal).toHaveValue("Recovered draft"));
    expect(screen.getByText(/Draft saved to SQLite/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Save Check-In" }));

    await screen.findByText(/Saved check-in for/);
    expect(screen.queryByText(/Draft saved to SQLite/)).not.toBeInTheDocument();
    expect(api.saveCheckIn).toHaveBeenCalledWith(
      date,
      expect.objectContaining({ journal: "Recovered draft" }),
    );
  });

  it("persists reminder settings after a user change", async () => {
    setView("settings");
    const user = userEvent.setup();

    render(<App />);
    const reminderHeading = await screen.findByRole("heading", { name: "Check-In Reminder" });
    const checkbox = within(reminderHeading.closest("article")!).getByRole("checkbox", {
      name: "Enable Check-In reminder",
    });
    expect(screen.queryByText("Email text")).not.toBeInTheDocument();
    await user.click(checkbox);

    await waitFor(() =>
      expect(api.saveCheckinReminderSettings).toHaveBeenCalledWith(
        { enabled: true, notifyAfter: "21:00" },
        expect.any(AbortSignal),
      ),
    );
  });

  it("requires explicit No and reapplication after edits, preserving individual answers", async () => {
    setView("settings");
    const user = userEvent.setup();
    const yesterday = shiftIsoDate(todayIso(), -1);
    api.saveQuestionSettings.mockImplementationOnce(async (questions) => ({
      questions, backfill: { count: 7, entries: [] },
    }));
    render(<App />);
    await user.click(await screen.findByRole("button", { name: "Add" }));
    await user.selectOptions(screen.getByLabelText("Input type"), "boolean");
    const checkbox = screen.getByRole("checkbox", { name: "Answer past days" });
    expect(checkbox).not.toBeChecked();
    await user.click(checkbox);
    const save = screen.getByRole("button", { name: "Save" });
    const apply = screen.getByRole("button", { name: "Apply answer" });
    const bulk = within(screen.getByRole("group", { name: "Answer" }));
    const row = within(screen.getByRole("group", { name: "Previous days" }));
    expect(apply).toBeDisabled();
    expect(save).toBeDisabled();
    expect(row.getAllByRole("button")).toHaveLength(7);
    await user.click(bulk.getByRole("button", { name: "No" }));
    await user.click(row.getByRole("button", { name: `${yesterday}, No` }));
    const editor = within(screen.getByRole("group", { name: "Day answer" }));
    await user.click(editor.getByRole("button", { name: "Yes" }));
    await user.click(apply);
    expect(save).toBeEnabled();
    await user.click(bulk.getByRole("button", { name: "Yes" }));
    expect(save).toBeDisabled();
    await user.click(bulk.getByRole("button", { name: "No" }));
    expect(row.getByRole("button", { name: `${yesterday}, Yes, override` })).toBeVisible();
    await user.click(apply);
    await user.type(screen.getByLabelText("Question prompt"), "?");
    expect(save).toBeDisabled();
    await user.click(apply);
    expect(api.saveQuestionSettings).not.toHaveBeenCalled();
    api.fetchCorrelationValues.mockRejectedValueOnce(new Error("Refresh unavailable"));
    await user.click(save);
    expect(await screen.findByText("Backfilled 7 previous days.")).toBeVisible();
    expect(api.saveQuestionSettings).toHaveBeenCalledOnce();
    expect(api.saveQuestionSettings.mock.calls[0][2]).toEqual({
      questionId: api.saveQuestionSettings.mock.calls[0][0].at(-1).id,
      value: false,
      fromDate: shiftIsoDate(todayIso(), -7),
      toDate: yesterday,
      overrides: { [yesterday]: true },
    });
    expect(api.saveCheckIn).not.toHaveBeenCalled();
    expect(api.saveCheckInDraft).not.toHaveBeenCalled();
  });

  it("clears overrides, bounds custom dates, and keeps opt-out saves unchanged", async () => {
    setView("settings");
    const user = userEvent.setup();
    render(<App />);
    await user.click(await screen.findByRole("button", { name: "Add" }));
    const checkbox = screen.getByRole("checkbox", { name: "Answer past days" });
    await user.click(checkbox);
    const apply = screen.getByRole("button", { name: "Apply answer" });
    await user.type(screen.getByPlaceholderText("Enter an answer"), "  ");
    expect(apply).toBeDisabled();
    await user.type(screen.getByPlaceholderText("Enter an answer"), "Sample");
    const row = within(screen.getByRole("group", { name: "Previous days" }));
    await user.click(row.getAllByRole("button")[0]);
    const day = within(screen.getByRole("group", { name: "Day answer" }));
    await user.type(day.getByRole("textbox"), " override");
    await user.click(day.getByRole("button", { name: "Use bulk answer" }));
    expect(row.queryByRole("button", { name: /override/ })).toBeNull();
    await user.click(apply);
    await user.selectOptions(screen.getByRole("combobox", { name: "Range" }), "custom");
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    fireEvent.change(screen.getByLabelText("To"), { target: { value: todayIso() } });
    expect(apply).toBeDisabled();
    await user.click(checkbox);
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(api.saveQuestionSettings).toHaveBeenCalledWith(expect.any(Array));
    expect(api.saveCheckIn).not.toHaveBeenCalled();
  });

  it("keeps the overlay scrollbar in sync with native horizontal scrolling", async () => {
    setView("settings");
    const user = userEvent.setup();
    render(<App />);
    await user.click(await screen.findByRole("button", { name: "Add" }));
    await user.click(screen.getByRole("checkbox", { name: "Answer past days" }));
    const row = screen.getByRole("group", { name: "Previous days" });
    Object.defineProperties(row, {
      clientWidth: { value: 240 },
      scrollWidth: { value: 780 },
    });
    await user.selectOptions(screen.getByRole("combobox", { name: "Range" }), "14");
    const slider = screen.getByRole("slider", { name: "Scroll previous days" });
    expect(slider).toHaveAttribute("max", "540");
    fireEvent.change(slider, { target: { value: "420" } });
    expect(row.scrollLeft).toBe(420);
    row.scrollLeft = 100;
    fireEvent.scroll(row);
    expect(slider).toHaveValue("100");
    expect(row.closest("[data-swipe-ignore]")).not.toBeNull();
    expect(within(row).getAllByRole("button")).toHaveLength(14);
  });

  it("persists question deletion immediately", async () => {
    setView("settings");
    const user = userEvent.setup();

    render(<App />);
    await user.click(await screen.findByRole("button", { name: /Journal/ }));
    await user.click(screen.getByRole("button", { name: "Delete question" }));

    const dialog = screen.getByRole("dialog", { name: "Delete this question?" });
    expect(within(dialog).getByText(/“Journal” will be removed/)).toBeInTheDocument();
    expect(api.saveQuestionSettings).not.toHaveBeenCalled();
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(api.saveQuestionSettings).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Delete question" }));
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Delete" }));

    await waitFor(() => expect(api.saveQuestionSettings).toHaveBeenCalledOnce());
    const savedQuestions = api.saveQuestionSettings.mock.calls[0][0] as CheckInQuestion[];
    expect(savedQuestions.some((question) => question.id === JOURNAL_QUESTION.id)).toBe(false);
  });

  it("keeps an intentionally empty question library empty", async () => {
    setView("settings");
    api.fetchQuestionSettings.mockResolvedValue({ questions: [], configured: true });

    render(<App />);
    const heading = await screen.findByRole("heading", { name: "Asked Questions" });
    const questionPanel = within(heading.closest("article")!);

    await waitFor(() => expect(questionPanel.getAllByRole("button")).toHaveLength(1));
    expect(questionPanel.getByRole("button", { name: "Add" })).toBeInTheDocument();
  });

  it("persists moving a question to another section immediately", async () => {
    setView("settings");
    const user = userEvent.setup();
    api.fetchQuestionSettings.mockResolvedValue({
      questions: [
        JOURNAL_QUESTION,
        { ...JOURNAL_QUESTION, id: "stress", prompt: "Stress", section: "Stress & Mind" },
      ],
    });

    render(<App />);
    await user.click(await screen.findByRole("button", { name: /Journal/ }));
    await user.selectOptions(screen.getAllByRole("combobox")[0], "Stress & Mind");

    await waitFor(() => expect(api.saveQuestionSettings).toHaveBeenCalledOnce());
    const savedQuestions = api.saveQuestionSettings.mock.calls[0][0] as CheckInQuestion[];
    expect(savedQuestions.find((question) => question.id === JOURNAL_QUESTION.id)?.section).toBe(
      "Stress & Mind",
    );
  });

  it("moves through the primary tabs with horizontal swipes", async () => {
    setView("dashboard");
    render(<App />);
    const main = screen.getByRole("main");

    const swipe = (fromX: number, toX: number, fromY = 200, toY = 205) => {
      fireEvent.touchStart(main, { touches: [{ clientX: fromX, clientY: fromY }] });
      fireEvent.touchEnd(main, { changedTouches: [{ clientX: toX, clientY: toY }] });
    };
    const expectActive = async (name: string) => {
      await waitFor(() =>
        expect(screen.getByRole("button", { name })).toHaveClass("bg-accent"),
      );
    };

    swipe(300, 180);
    await expectActive("Correlation");
    swipe(300, 180);
    await expectActive("Check-In");
    swipe(300, 180);
    await expectActive("Settings");
    swipe(300, 180);
    await expectActive("Settings");
    swipe(180, 300);
    await expectActive("Check-In");
  });

  it("does not change tabs for a mostly vertical gesture", async () => {
    setView("dashboard");
    render(<App />);
    const main = screen.getByRole("main");

    fireEvent.touchStart(main, { touches: [{ clientX: 220, clientY: 300 }] });
    fireEvent.touchEnd(main, { changedTouches: [{ clientX: 140, clientY: 120 }] });

    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Dashboard" })).toHaveClass("bg-accent"),
    );
  });

  it("keeps a Check-In card swipe within date navigation", async () => {
    setView("checkin");
    render(<App />);
    const panel = await screen.findByRole("article", { name: "Daily Check-In" });
    const dateInput = within(panel).getByDisplayValue(todayIso());
    const previousDate = new Date();
    previousDate.setDate(previousDate.getDate() - 1);
    const previousDateIso = new Date(
      previousDate.getTime() - previousDate.getTimezoneOffset() * 60_000,
    ).toISOString().slice(0, 10);
    Object.defineProperty(panel, "setPointerCapture", { value: vi.fn() });
    const card = panel.querySelector("[data-checkin-date-swipe]")!;

    fireEvent.touchStart(card, { touches: [{ clientX: 120, clientY: 200 }] });
    fireEvent.pointerDown(card, {
      clientX: 120,
      clientY: 200,
      pointerId: 1,
      pointerType: "touch",
    });
    fireEvent.pointerUp(panel, {
      clientX: 220,
      clientY: 205,
      pointerId: 1,
      pointerType: "touch",
    });
    fireEvent.touchEnd(panel, { changedTouches: [{ clientX: 220, clientY: 205 }] });

    await waitFor(() => expect(dateInput).toHaveValue(previousDateIso));
    expect(screen.getByRole("button", { name: "Check-In" })).toHaveClass("bg-accent");
    expect(screen.getByRole("button", { name: "Correlation" })).not.toHaveClass("bg-accent");
  });

  it.each([
    ["header", "Correlation"],
    ["weekday", "Check-In"],
    ["question", "Check-In"],
    ["card margin", "Correlation"],
    ["screen margin", "Correlation"],
    ["gap", "Correlation"],
  ] as const)("routes a swipe starting in the %s to the correct navigation", async (area, tab) => {
    setView("checkin");
    render(<App />);
    const panel = await screen.findByRole("article", { name: "Daily Check-In" });
    const dateInput = within(panel).getByDisplayValue(todayIso());
    Object.defineProperty(panel, "setPointerCapture", { value: vi.fn() });
    const weekday = panel.querySelector("[data-checkin-date-swipe]")!;
    const targets = {
      header: screen.getByRole("heading", { name: "Daily Check-In" }),
      weekday,
      question: within(panel).getByText("Journal"),
      "card margin": panel,
      "screen margin": screen.getByRole("main").parentElement!,
      gap: weekday.parentElement!,
    };
    const target = targets[area];
    const endTarget = tab === "Check-In" ? panel : weekday;

    fireEvent.pointerDown(target, { pointerId: 1, pointerType: "touch", clientX: 100, clientY: 200 });
    fireEvent.touchStart(target, { touches: [{ clientX: 100, clientY: 200 }] });
    fireEvent.touchMove(endTarget, { touches: [{ clientX: 220, clientY: 202 }] });
    fireEvent.pointerUp(endTarget, { pointerId: 1, pointerType: "touch", clientX: 220, clientY: 202 });
    fireEvent.touchEnd(endTarget, { changedTouches: [{ clientX: 220, clientY: 202 }] });

    await waitFor(() => expect(screen.getByRole("button", { name: tab, exact: true })).toHaveClass("bg-accent"));
    expect(dateInput).toHaveValue(tab === "Correlation" ? todayIso() : shiftIsoDate(todayIso(), -1));
  });

  it("keeps slider gestures inside a question card from navigating dates or tabs", async () => {
    setView("checkin");
    api.fetchQuestionSettings.mockResolvedValue({
      questions: [{ ...JOURNAL_QUESTION, id: "score", prompt: "Score", inputType: "slider", min: 0, max: 10 }],
    });
    render(<App />);
    const slider = await screen.findByRole("slider");
    const dateInput = screen.getByDisplayValue(todayIso());
    fireEvent.pointerDown(slider, { pointerId: 1, pointerType: "touch", clientX: 100, clientY: 200 });
    fireEvent.touchStart(slider, { touches: [{ clientX: 100, clientY: 200 }] });
    fireEvent.touchMove(slider, { touches: [{ clientX: 220, clientY: 202 }] });
    fireEvent.change(slider, { target: { value: "7" } });
    fireEvent.pointerUp(slider, { pointerId: 1, pointerType: "touch", clientX: 220, clientY: 202 });
    fireEvent.touchEnd(slider, { changedTouches: [{ clientX: 220, clientY: 202 }] });
    expect(slider).toHaveValue("7");
    expect(dateInput).toHaveValue(todayIso());
    expect(screen.getByRole("button", { name: "Check-In", exact: true })).toHaveClass("bg-accent");
  });

  it("uses an iOS-style lateral transition when swiping between tabs", async () => {
    setView("dashboard");
    render(<App />);
    const main = screen.getByRole("main");
    const animate = vi.fn(() => ({
      cancel: vi.fn(),
      finished: Promise.resolve(),
    }) as unknown as Animation);
    Object.defineProperty(main, "animate", { configurable: true, value: animate });

    fireEvent.touchStart(main, { touches: [{ clientX: 300, clientY: 200 }] });
    fireEvent.touchEnd(main, { changedTouches: [{ clientX: 180, clientY: 205 }] });

    await waitFor(() => expect(animate).toHaveBeenCalledTimes(2));
    expect(animate.mock.calls[0][0]).toEqual([
      { transform: "translate3d(0px, 0, 0)", opacity: 1 },
      { transform: "translate3d(-96px, 0, 0)", opacity: 0.76 },
    ]);
    expect(animate.mock.calls[1][0]).toEqual([
      { transform: "translate3d(96px, 0, 0)", opacity: 0.76 },
      { transform: "translate3d(0, 0, 0)", opacity: 1 },
    ]);
    expect(screen.getByRole("button", { name: "Correlation" })).toHaveClass("bg-accent");
  });

  it.each([
    ["dashboard", "Correlation", 300, 140, -160, -256],
    ["lab", "Dashboard", 100, 260, 160, 256],
  ] as const)("continues the %s tab swipe in the release direction", async (view, nextTab, startX, endX, dragged, exited) => {
    setView(view);
    render(<App />);
    const main = screen.getByRole("main");
    const animate = vi.fn(() => ({ cancel: vi.fn(), finished: Promise.resolve() }) as unknown as Animation);
    Object.defineProperty(main, "animate", { configurable: true, value: animate });
    fireEvent.touchStart(main, { touches: [{ clientX: startX, clientY: 200 }] });
    fireEvent.touchMove(main, { touches: [{ clientX: endX, clientY: 202 }] });
    expect(main).toHaveStyle({ transform: `translate3d(${dragged}px, 0, 0)` });
    fireEvent.touchEnd(main, { changedTouches: [{ clientX: endX, clientY: 202 }] });
    await waitFor(() => expect(animate).toHaveBeenCalledTimes(2));
    expect(animate.mock.calls[0][0][0].transform).toBe(`translate3d(${dragged}px, 0, 0)`);
    expect(animate.mock.calls[0][0][1].transform).toBe(`translate3d(${exited}px, 0, 0)`);
    expect(screen.getByRole("button", { name: nextTab, exact: true })).toHaveClass("bg-accent");
  });

  it("adds edge resistance when dragging past the first tab", () => {
    setView("dashboard");
    render(<App />);
    const main = screen.getByRole("main");

    fireEvent.touchStart(main, { touches: [{ clientX: 100, clientY: 200 }] });
    fireEvent.touchMove(main, { touches: [{ clientX: 300, clientY: 204 }] });

    expect(main).toHaveStyle({ transform: "translate3d(48px, 0, 0)" });
  });

  it("uses the compact two-column dashboard plot layout", async () => {
    setView("dashboard");
    render(<App />);

    const search = await screen.findByPlaceholderText("Search metrics and plots");
    await waitFor(() =>
      expect(screen.queryByText("Loading plot layout...")).not.toBeInTheDocument(),
    );
    const plot = (await screen.findByRole("button", {
      name: "Remove Recovery Index plot",
    })).closest("article");

    expect(search).toHaveClass("border", "border-[rgba(18,18,18,0.4)]");
    expect(plot?.parentElement).toHaveClass("grid-cols-2");
    expect(screen.queryByText(/Higher is better for Recovery Index/)).not.toBeInTheDocument();
    expect(screen.queryByText("Plot layout synced with SQLite.")).not.toBeInTheDocument();
  });

  it("uses the compact two-column correlation card layout", async () => {
    setView("lab");
    const records = generateMockRecords(90);
    api.fetchCorrelationValues.mockResolvedValue({
      values: records.slice(1).flatMap((record, index) => [
        {
          analysisDate: record.date,
          role: "predictor" as const,
          featureKey: "garmin:steps",
          valueNum: index * 1_000,
          valueText: null,
          valueBool: null,
          sourceDate: records[index].date,
          lagDays: -1,
          alignmentRule: "garmin_previous_day",
        },
        {
          analysisDate: record.date,
          role: "target" as const,
          featureKey: "metric:restingHr",
          valueNum: 46 + index,
          valueText: null,
          valueBool: null,
          sourceDate: record.date,
          lagDays: 0,
          alignmentRule: "metric_same_day",
        },
      ]),
    });
    api.fetchDashboardData.mockResolvedValue({
      records,
      importStatus: { state: "ok", lastImportAt: null, message: "Ready", errorDetail: null },
      notifications: { correlations: [] },
      meta: { source: "test", days: 90, availableDays: 90 },
      hrZoneBounds: null,
    });

    render(<App />);
    const badge = (await screen.findAllByText(/^(Meaningful|Exploratory)$/, {
      selector: "span",
    }))[0];
    const card = badge.closest("button");

    expect(card).toHaveClass("rounded-[18px]", "p-3");
    expect(card?.parentElement).toHaveClass("grid-cols-2");
  });

  it("explains all Training Effect predictors in the predictor selector", async () => {
    setView("lab");
    const user = userEvent.setup();
    render(<App />);

    const predictorSelector = (await screen.findAllByRole("button", { name: "Steps" }))[0];
    await user.click(predictorSelector);
    expect(
      screen.getAllByRole("button", { name: /About .*Training/ }),
    ).toHaveLength(6);
    const infoButton = screen.getByRole("button", {
      name: "About Strong Training Close to Sleep",
    });

    await user.hover(infoButton);
    expect(screen.getByRole("tooltip")).toHaveTextContent(
      "higher aerobic or anaerobic effect",
    );

    await user.click(
      screen.getByRole("option", { name: "Max Overall Training Effect (0-5)" }),
    );
    expect(
      screen.getByRole("button", { name: "About Max Overall Training Effect" }),
    ).toBeInTheDocument();
  });

  it("offers strength volume, sets, and reps as dashboard plots", async () => {
    setView("dashboard");
    const user = userEvent.setup();
    render(<App />);

    await user.click(await screen.findByRole("button", { name: "Add plot" }));

    expect(screen.getByRole("button", { name: "Strength Volume" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Strength Sets" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Strength Reps" })).toBeInTheDocument();
  });

  it("offers HR-to-Speed Ratio as a lower-is-better dashboard plot", async () => {
    setView("dashboard");
    const user = userEvent.setup();
    render(<App />);

    await user.click(await screen.findByRole("button", { name: "Add plot" }));
    await user.click(screen.getByRole("button", { name: "HR-to-Speed Ratio" }));

    expect(screen.getByText("HR-to-Speed Ratio")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Lower better" }));
    expect(screen.getByText("How should data be aggregated?")).toBeInTheDocument();
  });

  it("maps the internal sleep consistency key to the sleep timing variability UI name", async () => {
    setView("dashboard");
    mockInitialLoads({
      plots: [{
        ...RECOVERY_PLOT,
        id: "sleep-timing-variability-plot",
        key: "garmin:sleepConsistency",
        direction: "lower",
      }],
    });
    render(<App />);

    expect(await screen.findByRole("button", {
      name: "Remove Sleep Timing Variability plot",
    })).toBeInTheDocument();
    expect(screen.queryByText("Sleep Consistency")).not.toBeInTheDocument();
  });

  it("persists dashboard plot removal", async () => {
    setView("dashboard");
    const user = userEvent.setup();

    render(<App />);
    await waitFor(() =>
      expect(screen.queryByText("Loading plot layout...")).not.toBeInTheDocument(),
    );
    await user.click(await screen.findByRole("button", { name: "Remove Recovery Index plot" }));

    await waitFor(() =>
      expect(api.saveDashboardPlotSettings).toHaveBeenCalledWith([], expect.any(AbortSignal)),
    );
  });
});
