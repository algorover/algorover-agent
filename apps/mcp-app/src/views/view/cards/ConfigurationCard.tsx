import { useState } from "react";
import { venueDisplayName, fill, formatDecimal, formatFraction, formatPercentValue, marketList } from "@algorover/ui-kit";
import { DashboardAction } from "../../../components/DashboardAction.js";
import { localName, num, row, rows, str, unavailableCode } from "../../../model/presented.js";
import type { ViewCopy } from "../copy.js";
import { dateText, Facts, Metrics, StatusChip, unavailableText, type CardContext } from "../parts.js";

const EDITABLE = ["starting_balance", "leverage", "maker_fee_bps", "taker_fee_bps", "max_equivalent_leverage"] as const;
type Field = (typeof EDITABLE)[number];
const PERIODS = [30, 90, 365] as const;

export function ConfigurationCard({ host, locale, copy, view, handle, canAct }: CardContext) {
  const words = copy.configuration;
  const state = view.state;
  const workspace = row(state.workspace);
  const settings = row(workspace.settings);
  const target = row(workspace.target);
  const strategy = row(state.strategy);
  const [draft, setDraft] = useState<Record<Field, string> | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const managed = workspace.sizing_managed === true;
  const fields = EDITABLE.filter((field) => field === "starting_balance" || field.endsWith("fee_bps") || managed);
  const revision = num(workspace.revision) ?? 0;
  const error = row(state.action_error);

  if (view.status === "unavailable") {
    // Not installed, or another version installed: say that, not "try later" with a code.
    const code = unavailableCode(view);
    const installed = str(row(state.unavailable).installed_version);
    const reason = code === "strategy_not_installed" ? words.notInstalled
      : code === "strategy_identity_changed" && installed ? fill(words.otherVersion, { installed, version: str(strategy.version) })
        : unavailableText(code, copy);
    return (
      <>
        <header className="card-head"><h1>{words.title} · {localName(workspace.display_names, locale) || str(strategy.slug)}</h1><StatusChip status="unavailable" label={copy.backtest.status.unavailable} /></header>
        <p className="notice">{reason}</p>
      </>
    );
  }

  const shown = (field: Field) => {
    const value = num(settings[field]);
    if (field.endsWith("fee_bps") && value === null) {
      return fill(words.feeDefault, { value: formatDecimal(num(row(workspace.defaults)[field])) });
    }
    return field === "leverage" || field === "max_equivalent_leverage" ? `${formatDecimal(value)}×` : formatDecimal(value);
  };

  const edit = (field: Field, value: string) => setDraft((current) => (current === null ? current : { ...current, [field]: value }));

  const startEdit = () => {
    setProblem(null);
    setDraft(Object.fromEntries(fields.map((field) => [field, num(settings[field]) === null ? "" : String(settings[field])])) as Record<Field, string>);
  };

  const save = async () => {
    if (draft === null) return;
    const payload: Record<string, unknown> = {};
    for (const field of fields) {
      const raw = draft[field].trim();
      const before = num(settings[field]);
      const value = raw === "" && field.endsWith("fee_bps") ? null : Number(raw);
      if (value === null ? before === null : value === before) continue;
      if (value !== null && !withinLimits(field, value, row(workspace.constraints))) {
        setProblem(fill(words.invalid, { field: words.fields[field] }));
        return;
      }
      payload[field] = value;
    }
    if (!Object.keys(payload).length) return setDraft(null);
    await handle.act("save", payload);
    setDraft(null);
  };

  const run = row(state.last_run);
  const backtest = row(state.backtest);
  const job = row(backtest.job);
  const differences = Object.keys(run).length ? diff(settings, row(run.settings), fields, words) : [];
  return (
    <>
      <header className="card-head">
        <h1>{words.title} · {localName(workspace.display_names, locale) || str(workspace.display_name) || str(strategy.slug)}</h1>
        <StatusChip status={view.status === "stale" ? "attention" : view.status} label={view.status === "stale" ? copy.monitor.status.attention : str(strategy.version)} />
      </header>
      <p className="subtitle">{fill(revision > 0 ? words.revision : words.packageDefault, { name: str(workspace.name) || str(state.configuration), revision })}</p>
      {workspace.stale === true && <p className="notice">{fill(words.stale, { fields: (Array.isArray(workspace.conflicts) ? workspace.conflicts : []).join(", ") })}</p>}
      {workspace.stale !== true && workspace.editable === false && <p className="notice">{words.notEditable}</p>}
      {str(error.code) && <p className="notice">{fill(words.failed[str(error.action)] ?? words.failed.save, { code: str(error.code) })}</p>}
      {handle.refused && <p className="notice">{copy.common.refused}</p>}

      <section className="group">
        <h2>{words.editable}</h2>
        {draft === null ? (
          <Facts items={fields.map((field) => [words.fields[field], shown(field)])} />
        ) : (
          <div className="form">
            {fields.map((field) => (
              <label key={field}>
                <span>{words.fields[field]}</span>
                {field === "leverage" ? (
                  <select value={draft[field]} onChange={(event) => edit(field, event.currentTarget.value)}>
                    {(Array.isArray(row(workspace.constraints).leverage_options) ? row(workspace.constraints).leverage_options as number[] : [])
                      .map((option) => <option key={option} value={String(option)}>{`${option}×`}</option>)}
                  </select>
                ) : (
                  <input type="number" inputMode="decimal" value={draft[field]}
                    placeholder={field.endsWith("fee_bps") ? fill(words.feeDefault, { value: formatDecimal(num(row(workspace.defaults)[field])) }) : undefined}
                    onChange={(event) => edit(field, event.currentTarget.value)} />
                )}
              </label>
            ))}
            {problem && <p className="notice" role="alert">{problem}</p>}
            <div className="actions">
              <button type="button" className="primary" disabled={handle.busy} onClick={() => void save()}>{words.save}</button>
              <button type="button" className="secondary" onClick={() => setDraft(null)}>{words.cancel}</button>
            </div>
          </div>
        )}
        {draft === null && canAct && workspace.editable === true && (
          <button type="button" className="secondary" onClick={startEdit}>{words.edit}</button>
        )}
      </section>

      <section className="group">
        <h2>{words.locked}</h2>
        <Facts items={[
          [words.fields.venue, venueDisplayName(str(target.venue))],
          [words.fields.markets, marketList(rows(target.markets).map((market) => str(market.instrument_id)))],
          [words.fields.base_currency, str(target.base_currency)],
          [words.fields.order_fraction, num(settings.order_fraction) !== null ? formatFraction(num(settings.order_fraction), locale) : ""],
          [words.fields.max_total_exposure_fraction, num(settings.max_total_exposure_fraction) !== null ? formatFraction(num(settings.max_total_exposure_fraction), locale) : ""],
        ]} />
      </section>

      {Object.keys(row(workspace.estimate)).length > 0 && (
        <section className="group">
          <h2>{words.estimate}</h2>
          <Facts items={[
            [words.orderNotional, `${formatDecimal(num(row(workspace.estimate).order_notional))} ${str(target.base_currency)}`.trim()],
            [words.maxNotional, num(row(workspace.estimate).max_notional) !== null ? `${formatDecimal(num(row(workspace.estimate).max_notional))} ${str(target.base_currency)}`.trim() : ""],
          ]} />
          <p className="detail">{words.estimateNote}</p>
        </section>
      )}

      <section className="group">
        <h2>{Object.keys(run).length ? fill(words.lastRun, { date: dateText(row(run.period).end, locale) }) : words.noRun}</h2>
        {Object.keys(run).length > 0 && (
          <>
            {differences.length ? <ul className="diff">{differences.map((line) => <li key={line}>{line}</li>)}</ul> : <p className="detail">{words.same}</p>}
            <Metrics items={[
              { label: copy.backtest.metrics.return_pct, value: formatPercentValue(num(row(run.metrics).return_pct)) },
              { label: copy.backtest.metrics.max_drawdown_pct, value: formatPercentValue(num(row(run.metrics).max_drawdown_pct)) },
              { label: copy.backtest.metrics.sharpe, value: formatDecimal(num(row(run.metrics).sharpe)) },
            ]} />
          </>
        )}
      </section>

      {Object.keys(backtest).length > 0 && (
        <section className="group">
          <p className="status">{["completed"].includes(str(job.state)) ? words.backtestDone
            : fill(words.backtestState, { state: copy.backtest.status[str(job.state) || "queued"] ?? str(job.state) })}</p>
          <Metrics items={[
            { label: copy.backtest.metrics.return_pct, value: formatPercentValue(num(row(backtest.metrics).return_pct)) },
            { label: copy.backtest.metrics.max_drawdown_pct, value: formatPercentValue(num(row(backtest.metrics).max_drawdown_pct)) },
            { label: copy.backtest.metrics.sharpe, value: formatDecimal(num(row(backtest.metrics).sharpe)) },
          ]} />
        </section>
      )}

      {canAct && workspace.stale !== true && draft === null && (
        <div className="actions">
          {PERIODS.map((days) => (
            <button key={days} type="button" className="secondary" disabled={handle.busy || view.status === "working"}
              onClick={() => void handle.act("backtest", { period_days: days })}>{fill(words.backtest, { days })}</button>
          ))}
        </div>
      )}
      <DashboardAction host={host} locale={locale} target={{ kind: "page", page: "strategies" }} label={words.dashboard} />
    </>
  );
}

function withinLimits(field: Field, value: number, constraints: Record<string, unknown>): boolean {
  if (!Number.isFinite(value)) return false;
  if (field === "starting_balance") {
    const limits = row(constraints.starting_balance);
    return value >= (num(limits.minimum) ?? 1) && value <= (num(limits.maximum) ?? 1e12);
  }
  if (field === "leverage") return (Array.isArray(constraints.leverage_options) ? constraints.leverage_options : []).includes(value);
  if (field === "max_equivalent_leverage") {
    const limits = row(constraints.max_equivalent_leverage);
    return value > (num(limits.minimum_exclusive) ?? 0) && value <= (num(limits.maximum) ?? 125);
  }
  const fee = row(constraints.fee_bps);
  return value >= (num(fee.minimum) ?? 0) && value <= (num(fee.maximum) ?? 10_000);
}

function diff(now: Record<string, unknown>, then: Record<string, unknown>, fields: readonly Field[], words: ViewCopy["configuration"]): string[] {
  return fields.filter((field) => num(now[field]) !== null && num(then[field]) !== null && num(now[field]) !== num(then[field]))
    .map((field) => `${words.fields[field]}: ${formatDecimal(num(then[field]))} → ${formatDecimal(num(now[field]))}`);
}
