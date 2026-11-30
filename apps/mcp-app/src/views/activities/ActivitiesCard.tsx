import { useState } from "react";
import { appLog, canOpenLinks, openExternalLink } from "../../bridge/host.js";
import type { CardProps } from "../../bridge/shell.js";
import { parseActivitiesEnvelope, type ActivitiesLocale, type ActivityItem } from "../../model/activities.js";

// What algorover_activities returned, as cards: the running activities in the order operators set,
// each with the link of its own page. The card adds nothing and reads nothing by itself.

const copies = {
  en: {
    eyebrow: "Activities", title: "Current activities", empty: "No activity right now.",
    unavailable: "Activities cannot be retrieved at the moment. Please try again later.",
    invalid: "Activities could not be displayed.", loading: "Loading activities…",
    details: "Details", view: "View activity",
    blocked: "This link could not be opened here. Copy it into your browser:",
  },
  "zh-CN": {
    eyebrow: "活动", title: "当前活动", empty: "当前暂无活动。",
    unavailable: "暂时无法获取活动，请稍后再试。",
    invalid: "活动暂时无法展示。", loading: "正在加载活动…",
    details: "活动详情", view: "查看活动",
    blocked: "无法在这里打开链接，请复制到浏览器：",
  },
  "zh-TW": {
    eyebrow: "活動", title: "目前活動", empty: "目前暫無活動。",
    unavailable: "暫時無法取得活動，請稍後再試。",
    invalid: "活動暫時無法顯示。", loading: "正在載入活動…",
    details: "活動詳情", view: "查看活動",
    blocked: "無法在這裡開啟連結，請複製到瀏覽器：",
  },
  ko: {
    eyebrow: "이벤트", title: "진행 중인 이벤트", empty: "현재 진행 중인 이벤트가 없습니다.",
    unavailable: "지금은 이벤트를 불러올 수 없습니다. 잠시 후 다시 시도해 주세요.",
    invalid: "이벤트를 표시할 수 없습니다.", loading: "이벤트를 불러오는 중…",
    details: "이벤트 상세", view: "이벤트 보기",
    blocked: "여기에서 링크를 열 수 없습니다. 브라우저에 복사해 주세요:",
  },
} as const;

function ActivityArticle({ activity, locale, host }: { activity: ActivityItem; locale: ActivitiesLocale; host: CardProps["host"] }) {
  const copy = copies[locale];
  // A host that cannot open links, or refused this one, leaves the address to copy.
  const [blocked, setBlocked] = useState(false);
  const open = async () => {
    if (host === null || !canOpenLinks(host)) {
      setBlocked(true);
      return;
    }
    let opened = false;
    try {
      opened = await openExternalLink(host, activity.url);
    } catch {
      opened = false;
    }
    appLog(host, opened ? "info" : "warning", "activity_link_open", { activity_id: activity.id, opened });
    setBlocked(!opened);
  };
  return (
    <article className="activity">
      <div className="activity-content">
        <h2>{activity.title}</h2>
        <p className="activity-description">{activity.description}</p>
        {activity.details && (
          <details className="activity-details">
            <summary>{copy.details}</summary>
            <p>{activity.details}</p>
          </details>
        )}
        {blocked && (
          <p className="activity-link" role="status">
            {copy.blocked} <span className="activity-url">{activity.url}</span>
          </p>
        )}
      </div>
      <button type="button" className="activity-action" onClick={() => void open()}>
        {copy.view} <span aria-hidden="true">↗</span>
      </button>
    </article>
  );
}

export function ActivitiesCard({ host, toolResult, connectFailed }: CardProps) {
  const envelope = toolResult === null ? null : parseActivitiesEnvelope(toolResult.structuredContent);
  if (connectFailed || (toolResult !== null && (toolResult.isError === true || envelope === null))) {
    return <section className="state-panel error-state" role="alert">{copies.en.invalid}</section>;
  }
  if (envelope === null) {
    return (
      <section className="state-panel loading-state" role="status">
        <i className="loading-bar" />
        <p>{copies.en.loading}</p>
      </section>
    );
  }
  const copy = copies[envelope.locale];
  return (
    <>
      <header className="page-header">
        <p className="eyebrow">{`AlgoRover · ${copy.eyebrow}`}</p>
        <h1>{copy.title}</h1>
      </header>
      {!envelope.available ? (
        <section className="state-panel error-state" role="alert">{copy.unavailable}</section>
      ) : envelope.activities.length === 0 ? (
        <section className="state-panel empty-state" role="status">{copy.empty}</section>
      ) : (
        <section className="activities-list">
          {envelope.activities.map((activity) => (
            <ActivityArticle key={activity.id} activity={activity} locale={envelope.locale} host={host} />
          ))}
        </section>
      )}
    </>
  );
}
