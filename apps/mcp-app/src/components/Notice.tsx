type NoticeAction = { label: string; run: () => void };

export function Notice({ text, tone = "info", detail, action, more }: {
  text: string;
  tone?: "info" | "error";
  /** The unnamed reason behind a failure, shown small under the message. */
  detail?: string;
  action?: NoticeAction;
  /** Another way forward when trying again cannot help. */
  more?: NoticeAction;
}) {
  return (
    <section className={tone === "error" ? "notice error" : "notice loading"} role={tone === "error" ? "alert" : "status"}>
      <p>{text}</p>
      {detail && <p className="detail">{detail}</p>}
      {action && <button type="button" className="secondary" onClick={action.run}>{action.label}</button>}
      {more && <button type="button" className="secondary" onClick={more.run}>{more.label}</button>}
    </section>
  );
}
