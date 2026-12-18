import clsx from "clsx";
import { ChevronDown, CircleHelp } from "lucide-react";
import { type CSSProperties, useLayoutEffect, useRef, useState } from "react";
import { type QuestionBackfillRequest } from "../lib/api";
import { shiftIsoDate } from "../lib/dateAlignment";
import { parseClockTimeToMinutes } from "../lib/time";
import { type CheckInQuestion } from "../lib/types";
import { type AnswerValue, QuestionAnswerInput } from "./QuestionAnswerInput";

type RangePreset = "all" | "7" | "14" | "30" | "custom";

export interface BackfillDraft {
  preset: RangePreset;
  fromDate: string;
  toDate: string;
  value?: AnswerValue;
  overrides: Record<string, AnswerValue>;
  applied?: { question: CheckInQuestion; request: QuestionBackfillRequest };
}

function validAnswer(question: CheckInQuestion, value: AnswerValue | undefined): value is AnswerValue {
  if (question.inputType === "boolean") return typeof value === "boolean";
  if (question.inputType === "slider") {
    const { min = 0, max = 10, step = 1 } = question;
    if (typeof value !== "number" || !Number.isFinite(value)) return false;
    if (min >= max || value < min || value > max || step <= 0) return false;
    const ticks = (value - min) / step;
    return Number.isFinite(ticks) && Math.abs(ticks - Math.round(ticks)) <= 1e-8;
  }
  if (typeof value !== "string" || !value.trim()) return false;
  if (question.inputType === "time") return parseClockTimeToMinutes(value) !== null;
  if (question.inputType === "multi-choice") return !!question.options?.some((o) => o.id === value);
  return question.inputType === "text";
}

function dateLabel(date: string) {
  return date.split("-").reverse().join("/");
}

function resolveRange(draft: BackfillDraft, first: string, last: string) {
  if (draft.preset === "custom") {
    const { fromDate, toDate } = draft;
    if (!shiftIsoDate(fromDate, 0) || !shiftIsoDate(toDate, 0)) return null;
    return first <= fromDate && fromDate <= toDate && toDate <= last ? { fromDate, toDate } : null;
  }
  const start = draft.preset === "all" ? first : shiftIsoDate(last, 1 - Number(draft.preset));
  return { fromDate: start && start > first ? start : first, toDate: last };
}

export function appliedBackfill(
  draft: BackfillDraft | undefined,
  question: CheckInQuestion,
  first: string | null,
  last: string | null,
) {
  if (!draft?.applied || draft.applied.question !== question || !first || !last) return;
  const { request } = draft.applied;
  const range = resolveRange(draft, first, last);
  if (range?.fromDate === request.fromDate && range.toDate === request.toDate) return request;
}

function answerLabel(question: CheckInQuestion, value?: AnswerValue) {
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (question.inputType === "multi-choice") return question.options?.find((o) => o.id === value)?.label;
  return value;
}

function DateStrip({
  dates, question, draft, selected, onSelect,
}: {
  dates: string[];
  question: CheckInQuestion;
  draft: BackfillDraft;
  selected?: string;
  onSelect: (date: string) => void;
}) {
  const strip = useRef<HTMLDivElement>(null);
  const thumb = useRef<HTMLInputElement>(null);
  const [scroll, setScroll] = useState({ max: 0, fraction: 1 });

  useLayoutEffect(() => {
    const row = strip.current!;
    const measure = () => {
      // Overlay scrollbars disappear on iOS and macOS. Keep a draggable thumb there.
      const overlay = row.offsetHeight === row.clientHeight;
      setScroll({
        max: overlay ? row.scrollWidth - row.clientWidth : 0,
        fraction: row.clientWidth / row.scrollWidth,
      });
      if (thumb.current) thumb.current.valueAsNumber = row.scrollLeft;
    };
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(row);
    return () => observer.disconnect();
  }, [dates.length]);

  return (
    <div data-swipe-ignore className="w-full min-w-0">
      <div
        ref={strip}
        role="group"
        aria-label="Previous days"
        className="scrollbar-thin flex w-full touch-auto flex-nowrap gap-0.5 overflow-x-auto overscroll-x-contain"
        onScroll={(event) => {
          if (thumb.current) thumb.current.valueAsNumber = event.currentTarget.scrollLeft;
        }}
      >
        {dates.map((day) => {
          const override = draft.overrides[day];
          const answer = answerLabel(question, override ?? draft.value) ?? "—";
          return (
            <button
              key={day}
              type="button"
              aria-expanded={selected === day}
              aria-label={`${day}, ${answer}${override !== undefined ? ", override" : ""}`}
              className="focusable metric-number grid min-h-11 w-11 shrink-0 place-items-center whitespace-nowrap rounded-lg px-0.5 focus-visible:!outline-offset-[-2px]"
              onClick={() => onSelect(day)}
            >
              <span className={clsx(
                "pointer-events-none grid w-full min-w-0 justify-items-center rounded-lg border px-0.5 py-1 text-xs leading-none",
                selected === day ? "border-accent" : "border-transparent",
                override !== undefined
                  ? "bg-[color-mix(in_srgb,var(--accent)_10%,white)] font-semibold text-accent"
                  : "bg-subsurface",
              )}>
                {dateLabel(day).slice(0, 5)}
                <span className={clsx("mt-0.5 block w-full truncate", override === undefined && "text-muted")}>{answer}</span>
              </span>
            </button>
          );
        })}
      </div>
      {scroll.max > 0 && (
        <input
          type="range"
          aria-label="Scroll previous days"
          className="backfill-scroll focusable block h-6 w-full cursor-pointer appearance-none"
          style={{ "--thumb-width": `${scroll.fraction * 100}%` } as CSSProperties}
          min={0}
          max={scroll.max}
          ref={thumb}
          defaultValue={0}
          onChange={(event) => { strip.current!.scrollLeft = event.currentTarget.valueAsNumber; }}
        />
      )}
    </div>
  );
}

export function QuestionBackfill({
  question, first, last, draft, onChange,
}: {
  question: CheckInQuestion;
  first: string | null;
  last: string | null;
  draft?: BackfillDraft;
  onChange: (draft?: BackfillDraft) => void;
}) {
  const [help, setHelp] = useState(false);
  const [editing, setEditing] = useState<string>();
  const available = first !== null && last !== null && first <= last;
  const range = available && draft ? resolveRange(draft, first, last) : null;
  const dates: string[] = [];
  if (range) {
    for (let day: string | null = range.fromDate; day && day <= range.toDate; day = shiftIsoDate(day, 1)) {
      dates.push(day);
    }
  }
  const selected = editing && dates.includes(editing) ? editing : undefined;
  const overrides = Object.fromEntries(
    Object.entries(draft?.overrides ?? {}).filter(([day]) => range && day >= range.fromDate && day <= range.toDate),
  );
  const request = range && draft && validAnswer(question, draft.value)
    && Object.values(overrides).every((value) => validAnswer(question, value))
    ? { questionId: question.id, ...range, value: draft.value, overrides }
    : undefined;
  const applied = appliedBackfill(draft, question, first, last);
  const change = (patch: Partial<BackfillDraft>) => {
    if (draft) onChange({ ...draft, ...patch, applied: undefined });
  };
  const labelClass = "block text-[10px] uppercase tracking-[0.12em] text-muted";

  return (
    <div role="group" aria-label="Historical answers" className="min-w-0 space-y-2 rounded-2xl bg-panel px-3 pb-3 pt-1.5">
      <div className="flex items-center gap-1">
        <label className="flex min-h-11 items-center gap-2 text-sm font-semibold">
          <input
            className="focusable size-4 shrink-0 accent-accent"
            type="checkbox"
            checked={!!draft}
            disabled={!available && !draft}
            onChange={(event) => {
              setEditing(undefined);
              onChange(event.target.checked && available ? {
                preset: "7", fromDate: first, toDate: last, overrides: {},
              } : undefined);
            }}
          />
          Answer past days
        </label>
        <button
          aria-label="Answer past days help"
          aria-expanded={help}
          className="focusable grid size-11 shrink-0 place-items-center rounded-lg text-muted hover:bg-subsurface"
          type="button"
          onClick={() => setHelp(!help)}
        >
          <CircleHelp className="size-4" />
        </button>
      </div>
      {help && (
        <p className="text-xs text-muted">
          Tap a day to give it a different answer. Apply prepares your changes. Save writes them
          with the new question and keeps any existing answers.
        </p>
      )}
      {!available && <p className="text-xs text-muted">No earlier tracked days are available.</p>}
      {available && draft && (
        <>
          <label className="block space-y-1">
            <span className={labelClass}>Range</span>
            <span className="relative block">
              <select
                className="focusable h-11 w-full min-w-0 appearance-none rounded-2xl bg-subsurface pl-3 pr-8"
                aria-label="Range"
                value={draft.preset}
                onChange={(event) => {
                  const preset = event.target.value as RangePreset;
                  change(preset === "custom" && range ? { preset, ...range } : { preset });
                }}
              >
                <option value="7">Last 7 days</option>
                <option value="14">Last 14 days</option>
                <option value="30">Last 30 days</option>
                <option value="custom">Custom range</option>
                <option value="all">From the start</option>
              </select>
              <ChevronDown aria-hidden className="pointer-events-none absolute right-3 top-3.5 size-4" />
            </span>
          </label>
          {draft.preset === "custom" && (
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              {(["fromDate", "toDate"] as const).map((field) => (
                <label key={field}>
                  <span className={labelClass}>{field === "fromDate" ? "From" : "To"}</span>
                  <input
                    className="settings-date-time-input focusable h-11 rounded-2xl bg-subsurface px-3"
                    type="date"
                    min={first}
                    max={last}
                    value={draft[field]}
                    onChange={(event) => change({ [field]: event.target.value })}
                  />
                </label>
              ))}
            </div>
          )}
          {range ? (
            <p className="metric-number text-xs text-muted">
              <span className="whitespace-nowrap">{dateLabel(range.fromDate)}–{dateLabel(range.toDate)}</span>
              {" · "}<span className="whitespace-nowrap">{dates.length} {dates.length === 1 ? "day" : "days"}</span>
            </p>
          ) : <p className="text-xs text-error">Choose a valid range from {dateLabel(first)} to {dateLabel(last)}.</p>}
          <div role="group" aria-label="Answer">
            <p className={labelClass}>Answer</p>
            <QuestionAnswerInput
              compact
              requireExplicit
              panelClassName="bg-subsurface"
              question={question}
              value={draft.value}
              onChange={(value) => change({ value })}
            />
          </div>
          {range && (
            <DateStrip
              dates={dates}
              question={question}
              draft={draft}
              selected={selected}
              onSelect={(day) => setEditing(selected === day ? undefined : day)}
            />
          )}
          {selected && (
            <div role="group" aria-label="Day answer" className="rounded-xl bg-subsurface px-2.5">
              <div className="flex flex-wrap items-center justify-between gap-x-1">
                <p className="text-xs font-semibold">{dateLabel(selected)}</p>
                <button
                  className="focusable min-h-11 rounded-lg px-2 text-xs font-medium text-muted hover:text-ink"
                  type="button"
                  onClick={() => {
                    const next = { ...draft.overrides };
                    delete next[selected];
                    change({ overrides: next });
                    setEditing(undefined);
                  }}
                >
                  Use bulk answer
                </button>
              </div>
              <QuestionAnswerInput
                compact
                requireExplicit
                panelClassName="bg-panel"
                question={question}
                value={overrides[selected] ?? draft.value}
                onChange={(value) => change({ overrides: { ...draft.overrides, [selected]: value } })}
              />
            </div>
          )}
          <button
            className="focusable min-h-11 w-full rounded-capsule bg-accent px-4 text-sm font-semibold text-white disabled:opacity-60"
            disabled={!request || !!applied}
            type="button"
            onClick={() => {
              if (request) onChange({ ...draft, applied: { question, request } });
              setEditing(undefined);
            }}
          >
            Apply answer
          </button>
          <div role="status" className="empty:hidden text-xs font-medium text-success">
            {applied && `${dates.length} ${dates.length === 1 ? "day" : "days"} ready to save.`}
          </div>
        </>
      )}
    </div>
  );
}
