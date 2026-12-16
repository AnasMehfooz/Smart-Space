import { Component } from "react";
import { MiniOrb } from "./ui";

/** Keeps a render error from leaving a blank page. */
export default class ErrorBoundary extends Component {
  state = { error: null };

  static getDerivedStateFromError(error) {
    return { error };
  }

  render() {
    if (!this.state.error) return this.props.children;
    const de = document.documentElement.lang === "de";
    return (
      <div className="offline">
        <div className="offline-card">
          <MiniOrb size={64} className="dim" />
          <h1 className="display sm">{de ? "Etwas ist schiefgelaufen" : "Something went wrong"}</h1>
          <p className="lead">{String(this.state.error?.message || this.state.error)}</p>
          <button className="btn primary" onClick={() => window.location.reload()}>
            {de ? "Neu laden" : "Reload"}
          </button>
        </div>
      </div>
    );
  }
}
