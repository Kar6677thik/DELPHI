import { Component, type ReactNode } from 'react';

interface SectionBoundaryProps {
  /** What could not be shown, e.g. "Could not load the charts". */
  title: string;
  children: ReactNode;
}

/**
 * Keeps one section's failure from replacing the whole page: a lazy chunk that cannot load (during
 * a rollout the old page asks for a file the new version doesn't have), or an error while drawing.
 * A browser remembers a failed chunk, so the way back is to reload.
 */
export class SectionBoundary extends Component<SectionBoundaryProps, { failed: boolean }> {
  override state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  override render() {
    if (!this.state.failed) return this.props.children;
    return (
      <div
        role="alert"
        className="mt-10 rounded-md border border-red-300 bg-red-50 p-4 text-sm text-red-900"
      >
        <p className="font-semibold">{this.props.title}</p>
        <p className="mt-1">The rest of the page still works.</p>
        <button
          type="button"
          className="mt-2 underline underline-offset-4"
          onClick={() => {
            window.location.reload();
          }}
        >
          Reload the page
        </button>
      </div>
    );
  }
}
