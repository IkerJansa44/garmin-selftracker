import { appPath } from "../../lib/appPath";
import clsx from "clsx";
import { Download, FileText, LoaderCircle, Mail } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";

import {
  fetchMonthlyReportSettings,
  fetchMonthlyReportStatus,
  generateMonthlyReport,
  saveMonthlyReportSettings,
} from "../../lib/api";
import { type MonthlyReportSettings as Settings, type MonthlyReportStatus } from "../../lib/types";

const DEFAULT_SETTINGS: Settings = { enabled: false, sendAfter: "07:00" };
const SAVE_DELAY_MS = 350;

export function MonthlyReportSettings() {
  const [settings, setSettings] = useState(DEFAULT_SETTINGS);
  const [status, setStatus] = useState<MonthlyReportStatus | null>(null);
  const [month, setMonth] = useState(() => new Date().toISOString().slice(0, 7));
  const [message, setMessage] = useState("Loading monthly reports...");
  const [error, setError] = useState<string | null>(null);
  const [isStarting, setIsStarting] = useState(false);
  const [awaitingStatus, setAwaitingStatus] = useState(false);
  const [isReady, setIsReady] = useState(false);
  const lastSavedRef = useRef(JSON.stringify(DEFAULT_SETTINGS));

  const loadStatus = useCallback(async (signal?: AbortSignal) => {
    const next = await fetchMonthlyReportStatus(signal);
    setStatus(next);
    setAwaitingStatus(false);
    setError(null);
    if (next.job.running) {
      setMessage(`Generating ${next.job.runningMonth}... Missing Garmin days are imported first.`);
    } else if (next.job.lastError) {
      setError(`Report generation failed: ${next.job.lastError}`);
      setMessage("You can retry generation. Any previously generated PDF remains available below.");
    } else {
      setMessage("Ready. Reports use dashboard metrics and the prior 90-day baseline.");
    }
    return next;
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    const load = async () => {
      try {
        const [nextSettings] = await Promise.all([
          fetchMonthlyReportSettings(controller.signal),
          loadStatus(controller.signal),
        ]);
        setSettings(nextSettings);
        lastSavedRef.current = JSON.stringify(nextSettings);
        setIsReady(true);
      } catch (error) {
        if (!controller.signal.aborted) {
          setError(error instanceof Error ? error.message : "Failed to load monthly reports.");
          setMessage("Could not load monthly reports. Refresh this page to try again.");
        }
      }
    };
    void load();
    return () => controller.abort();
  }, [loadStatus]);

  useEffect(() => {
    if (!isReady || JSON.stringify(settings) === lastSavedRef.current) return;
    const controller = new AbortController();
    const timeoutId = window.setTimeout(async () => {
      try {
        const saved = await saveMonthlyReportSettings(settings, controller.signal);
        lastSavedRef.current = JSON.stringify(saved);
        setError(null);
        setMessage("Monthly report schedule saved.");
      } catch (error) {
        if (!controller.signal.aborted) {
          setError(error instanceof Error ? error.message : "Failed to save the schedule.");
        }
      }
    }, SAVE_DELAY_MS);
    return () => {
      window.clearTimeout(timeoutId);
      controller.abort();
    };
  }, [isReady, settings]);

  useEffect(() => {
    if (!awaitingStatus && !status?.job.running) return;
    const controller = new AbortController();
    let timeoutId: number;
    const poll = async () => {
      try {
        await loadStatus(controller.signal);
      } catch {
        if (!controller.signal.aborted) {
          setError("Could not refresh report progress. Retrying automatically; generation may still be running.");
        }
      } finally {
        if (!controller.signal.aborted) timeoutId = window.setTimeout(poll, 2500);
      }
    };
    timeoutId = window.setTimeout(poll, awaitingStatus ? 0 : 2500);
    return () => {
      window.clearTimeout(timeoutId);
      controller.abort();
    };
  }, [awaitingStatus, loadStatus, status?.job.running]);

  const generate = async (sendEmail: boolean, reportMonth = month) => {
    setIsStarting(true);
    setError(null);
    setMessage(sendEmail ? "Starting report generation and email delivery..." : "Starting report preview...");
    try {
      await generateMonthlyReport(reportMonth, sendEmail);
      setMonth(reportMonth);
      setAwaitingStatus(true);
      setMessage("Generation requested. Checking progress...");
    } catch (error) {
      setError(error instanceof Error ? error.message : "Failed to start report generation.");
      setMessage("Refresh the page to check whether generation started before retrying.");
    } finally {
      setIsStarting(false);
    }
  };

  const isRunning = isStarting || awaitingStatus || Boolean(status?.job.running);
  const codexReady = Boolean(status?.codex.authenticated);

  return (
    <article className="rounded-[24px] bg-subsurface p-5">
      <div className="mb-4 flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3 className="text-lg font-semibold">Monthly PDF Report</h3>
          <p className="mt-1 text-sm text-muted" role="status">
            {message}
          </p>
          {error && <p className="mt-2 break-words text-sm text-error" role="alert">{error}</p>}
        </div>
        <span className={clsx(
          "rounded-capsule px-3 py-2 text-xs font-semibold",
          codexReady ? "text-success bg-[color-mix(in_srgb,var(--success)_14%,white)]" : "text-warning bg-[color-mix(in_srgb,var(--warning)_14%,white)]",
        )}>
          {codexReady ? "Codex connected" : "Codex fallback active"}
        </span>
      </div>

      <div className="grid gap-3 md:grid-cols-2">
        <label className="flex items-center justify-between rounded-2xl bg-panel p-4 text-sm font-medium">
          Email automatically
          <input checked={settings.enabled} type="checkbox" onChange={(event) => setSettings((previous) => ({ ...previous, enabled: event.target.checked }))} />
        </label>
        <label className="min-w-0 rounded-2xl bg-panel p-4 text-sm">
          <span className="mb-2 block text-xs uppercase tracking-[0.14em] text-muted">First day, after</span>
          <input className="settings-date-time-input focusable h-11 rounded-2xl bg-subsurface px-3" disabled={!settings.enabled} type="time" value={settings.sendAfter} onChange={(event) => setSettings((previous) => ({ ...previous, sendAfter: event.target.value }))} />
        </label>
      </div>
      <p className="mt-2 text-xs text-muted">
        Covers the complete previous calendar month. If the app is offline on the first day, it sends the report when it next runs.
      </p>

      <div className="mt-3 flex flex-wrap items-end gap-3 rounded-2xl bg-panel p-4">
        <label className="min-w-0 flex-1 basis-44 text-sm">
          <span className="mb-2 block text-xs uppercase tracking-[0.14em] text-muted">Report month</span>
          <input className="settings-date-time-input focusable h-11 rounded-2xl bg-subsurface px-3" max={new Date().toISOString().slice(0, 7)} type="month" value={month} onChange={(event) => setMonth(event.target.value)} />
        </label>
        <button className="focusable min-h-11 rounded-capsule bg-subsurface px-4 text-sm font-semibold" disabled={!isReady || isRunning} type="button" onClick={() => void generate(false)}>
          <span className="inline-flex items-center gap-2">{isRunning ? <LoaderCircle className="size-4 animate-spin" /> : <FileText className="size-4" />} Generate PDF</span>
        </button>
        <button className="focusable min-h-11 rounded-capsule bg-accent px-4 text-sm font-semibold text-white" disabled={!isReady || isRunning} type="button" onClick={() => void generate(true)}>
          <span className="inline-flex items-center gap-2"><Mail className="size-4" /> Generate & email</span>
        </button>
      </div>

      {status?.report && (
        <div className="mt-3 flex flex-wrap items-center justify-between gap-3 rounded-2xl bg-panel p-4 text-sm">
          <div>
            <p className="font-semibold">Latest: {status.report.month}</p>
            <p className="text-muted">{status.report.analysisSource === "codex" ? "Written with Codex" : "Written with fallback text"}{status.report.emailedAt ? " · emailed" : " · PDF ready"}</p>
            <p className="text-xs text-muted">Generated {new Date(status.report.generatedAt).toLocaleString()}</p>
          </div>
          <a className="focusable inline-flex min-h-11 items-center gap-2 rounded-capsule bg-subsurface px-4 font-semibold" href={appPath(status.report.downloadUrl)} target="_blank" rel="noreferrer">
            <Download className="size-4" /> Open PDF
          </a>
        </div>
      )}

      {Boolean(status?.report?.warnings.length) && status?.report && (
        <div className="mt-3 rounded-2xl bg-panel p-4 text-sm">
          <p className="font-semibold">Saved warnings for {status.report.month}</p>
          <p className="mt-1 text-muted">These warnings belong to the PDF generated above. They do not describe the current connection. Regenerate that month to try again and replace its saved warnings.</p>
          <ul className="mt-2 list-disc space-y-1 pl-5 text-muted">
            {status.report.warnings.map((warning, index) => <li className="break-words" key={index}>{warning}</li>)}
          </ul>
          <button className="focusable mt-3 min-h-11 rounded-capsule bg-subsurface px-4 font-semibold" disabled={!isReady || isRunning} type="button" onClick={() => void generate(false, status.report!.month)}>
            Regenerate {status.report.month} PDF
          </button>
          <p className="mt-1 text-xs text-muted">Regenerates the PDF without sending an email.</p>
        </div>
      )}

      {!codexReady && (
        <p className="mt-3 text-xs text-muted">
          The report remains fully usable with deterministic copy. To enable Codex in Docker, run <code>docker compose run --rm api codex login --device-auth</code> once.
        </p>
      )}
    </article>
  );
}
