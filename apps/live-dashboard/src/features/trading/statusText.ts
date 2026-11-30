import { tr } from "../../api/client";
import { marketName } from "../../model/markets";
import type { Instance, Intent, ReconcileProblem, StateObject } from "./store";

export const stoppingStates = new Set(["stopping", "flattening"]);
export const stateLabel = (value: string) => tr(`trading.states.${value}`, { defaultValue: value });
export const modeLabel = (mode: string) => tr(`enums.mode.${mode}`, { defaultValue: mode });

export function reasonText(code: string, parameters: Record<string, unknown> = {}): string {
  const { mode, instrument_id: instrument, cause, via_company_proxy: viaProxy, ...rest } = parameters;
  // A cash (spot) account has no futures account to transfer into; its empty balance reads differently.
  const key = code === "starting_capital_insufficient" && rest.account_type === "CASH" ? `${code}_spot` : code;
  const text = tr(`trading.reasons.${key}`, {
    ...rest,
    ...(typeof mode === "string" ? { mode: modeLabel(mode) } : {}),
    ...(typeof instrument === "string" ? { instrument_id: marketName(instrument) } : {}),
    defaultValue: code,
  });
  // A failed connect names why (a refused key, a missing permission, silence), not only that it failed.
  const plain = typeof cause === "string" ? tr(`trading.connectionCauses.${cause}`, { defaultValue: "" }) : "";
  const why = viaProxy === true ? tr(`trading.connectionCausesProxy.${String(cause)}`, { defaultValue: plain }) : plain;
  return why ? `${text} ${why}` : text;
}

export function reasonLabel(object: StateObject): string {
  if (!object.reason) return "";
  const { detail, step, attempts, startup_attempts: startupAttempts, startup_limit: startupLimit, ...parameters } = object.reason.parameters;
  const text = reasonText(object.reason.code, parameters);
  const progress = stoppingStates.has(object.state) && typeof step === "string"
    ? tr("trading.stopProgress", {
      step: tr(`trading.stopSteps.${step}`, { defaultValue: step }), attempts: Number(attempts ?? 0),
    })
    // A node that failed to start says which attempt this was: while retrying, that the platform is on it; once
    // the limit is reached, that it stopped trying.
    : typeof startupAttempts === "number" && typeof startupLimit === "number"
      // Reaching the attempt limit does not mean reconnecting has stopped: an instance that already has a run record can keep connecting.
      ? tr(object.state === "failed" && startupAttempts >= startupLimit ? "trading.startupRetriesExhausted"
        : startupAttempts >= startupLimit ? "trading.startupRetryContinuing" : "trading.startupRetry",
        { attempt: startupAttempts, limit: startupLimit })
      : "";
  const words = progress ? `${text} · ${progress}` : text;
  return typeof detail === "string" && detail ? `${words} (${detail})` : words;
}

/** The engine is connecting (or retrying a connect that failed) and so has nothing to tell the instances yet. */
const connectingEngineStates = new Set(["connecting", "syncing"]);

export function instanceNoticeLines(instance: Instance, engine?: StateObject | null, openIntents: readonly Intent[] = []): string[] {
  const lines: string[] = [];
  const actual = instance.actual.state;
  const stopping = stoppingStates.has(actual);
  const stopped = actual === "stopped";
  // A strategy waiting on an engine that cannot connect waits for that, which the account header already
  // explains (the reason and its retries): the card says only what the wait is for, once.
  const waitingOnEngine = actual === "pending" && Boolean(engine?.reason) && connectingEngineStates.has(engine?.state ?? "");
  if (waitingOnEngine) {
    lines.push(tr("trading.notice.pendingOnEngine"));
  } else if (stopping || actual === "failed" || actual === "pending" || actual === "starting") {
    lines.push(tr(`trading.notice.${actual}`));
  }
  const reason = reasonLabel(instance.actual);
  if (reason && !(stopping && instance.actual.reason?.code === "strategy_stopping")) lines.push(reason);
  const recovery = instance.actual.recovery;
  if (actual === "failed" && instance.desired.state === "running") {
    // The desired state keeps the user's intent; say clearly that no strategy trading is happening now.
    lines.push(tr("trading.notice.failedWhileDesiredRunning"));
  }
  if (recovery) {
    lines.push(tr(`trading.notice.${recovery.exhausted ? "retryExhausted"
      : recovery.mode === "automatic" ? "retryAutomatic" : "actionRequired"}`));
  } else if (["stop_retry_exhausted", "flatten_retry_exhausted"].includes(instance.actual.reason?.code ?? "")) {
    lines.push(tr("trading.notice.retryExhausted"));
  }

  if (instance.risk.mode === "normal") return [...new Set(lines)];
  if (stopped) lines.push(tr("trading.notice.stoppedRisk"));
  if (!stopped && !stopping && actual !== "failed") {
    if (instance.risk.restrictions) {
      for (const mode of ["halted", "reduce_only"]) {
        const scopes = instance.risk.restrictions.filter((item) => item.mode === mode).map((item) => scopeLabel(item.scope));
        if (scopes.length) lines.push(tr(`trading.notice.${mode}`, { scope: scopes.join("、") }));
      }
    } else {
      lines.push(tr("trading.notice.reportedRisk", {
        mode: tr(`trading.risk.${instance.risk.mode}`, { defaultValue: instance.risk.mode }),
      }));
    }
    const hasRestingOpeningOrder = openIntents.some(order =>
      order.instance_id === instance.instance_id &&
      (order.state === "accepted" || order.state === "partially_filled") &&
      (order.reduce_only === false || order.reduce_only === 0) &&
      (instance.risk.restrictions?.some(item => item.mode === "reduce_only" &&
        (item.scope === "*" || item.scope === order.instrument_id)) ?? (instance.risk.mode === "reduce_only")));
    if (hasRestingOpeningOrder) {
      lines.push(tr("trading.notice.restingOrders"));
    }
  }
  for (const item of instance.risk.reasons) {
    if (stopping && item.code === "strategy_stopping") continue;
    lines.push(tr("trading.notice.riskReason", {
      scope: scopeLabel(item.scope ?? "*"),
      reason: reasonText(item.code),
      recovery: tr(`trading.notice.recovery.${item.code}`, {
        action: tr("trading.actions.release_halt"), defaultValue: "",
      }),
    }).trim());
  }
  return [...new Set(lines)];
}

function scopeLabel(scope: string): string {
  return scope === "*" ? tr("trading.notice.allMarkets") : marketName(scope);
}

export function riskActivityText(payload: Record<string, unknown>, name: string): string {
  const mode = tr(`trading.risk.${String(payload.mode)}`, { defaultValue: String(payload.mode) });
  if (payload.actual_state === "stopped") return tr("trading.activity.riskStopped", { name, mode });
  const text = tr("trading.activity.risk", { name, mode });
  if (typeof payload.actual_state === "string" && typeof payload.desired_state === "string") {
    return `${text} · ${tr("trading.activity.riskContext", {
      state: stateLabel(payload.actual_state), desired: stateLabel(payload.desired_state),
    })}`;
  }
  return `${text} · ${tr("trading.activity.riskOnly")}`;
}

export function blockedOrderText(payload: Record<string, unknown>, name: string): string {
  // An order on one market refused for another market's restriction (a package that requires every market).
  const blocking = typeof payload.blocking_instrument_id === "string" ? payload.blocking_instrument_id : "";
  return tr(blocking ? "trading.activity.orderBlockedBy" : "trading.activity.orderBlocked", {
    name, market: marketName(String(payload.instrument_id ?? "")), blocking: marketName(blocking),
    operation: tr(`trading.activity.orderOperations.${String(payload.operation)}`, { defaultValue: String(payload.operation) }),
    reason: reasonText(String(payload.reason ?? "")),
  });
}

export function reconcileProblemCode(problem: ReconcileProblem): string {
  // Older versions recorded a reconciliation wait timeout as network_unreachable; logs still keep that classification.
  if (problem.code === "network_unreachable" && problem.detail === "TimeoutError") return "read_timeout";
  return problem.code;
}

export function reconcileProblemCause(problem: ReconcileProblem): string {
  const code = reconcileProblemCode(problem);
  return tr(`credentials.check.results.${code}`, {
    defaultValue: tr(`trading.reasons.${code}`, { defaultValue: code }),
  });
}

export function reconcileProblemText(problem: ReconcileProblem | undefined): string {
  if (!problem) return "";
  const cause = reconcileProblemCause(problem);
  const text = tr("trading.reconcile.problem", {
    step: tr(`trading.reconcile.steps.${problem.step}`, { defaultValue: problem.step }),
    cause: problem.venue_code ? `${cause} (${problem.venue_code})` : cause,
  });
  return problem.diagnostic_ref ? `${text} · ${tr("trading.reconcile.reference", { ref: problem.diagnostic_ref })}` : text;
}

export function reconcileProblemHint(problem: ReconcileProblem | undefined): string {
  if (!problem) return "";
  const code = reconcileProblemCode(problem);
  const hint = tr(`credentials.check.hints.${code}`, { defaultValue: "" });
  return problem.via_company_proxy ? tr(`credentials.check.proxyHints.${code}`, { defaultValue: hint }) : hint;
}
