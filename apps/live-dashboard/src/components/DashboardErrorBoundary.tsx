import { Component, type ErrorInfo, type ReactNode } from "react"
import { tr } from "../api/client"
import { Button } from "./ui/button"

type Props = {
  children: ReactNode
  scope?: "page" | "section"
}

type State = { error: Error | null }

export class DashboardErrorBoundary extends Component<Props, State> {
  state: State = { error: null }

  static getDerivedStateFromError(error: Error): State {
    return { error }
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error("AlgoRover Dashboard render failed", error, info)
  }

  render() {
    if (!this.state.error) return this.props.children
    const section = this.props.scope === "section"
    return <div className="grid gap-3 rounded-lg border border-[var(--negative-border)] bg-[var(--negative-soft)] p-4 text-foreground" role="alert">
      <b>{tr(section ? "errors.sectionFailed" : "errors.pageFailed")}</b>
      <span className="text-xs leading-5 text-negative">{tr("errors.renderFailedHint")}</span>
      <div><Button type="button" variant="outline" size="sm" onClick={() => this.setState({ error: null })}>{tr("errors.retryView")}</Button></div>
    </div>
  }
}
