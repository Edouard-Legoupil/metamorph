/**
 * Shared in-app confirmation, required reason and toast feedback.
 *
 * The browser confirm/prompt popups these replace cannot be styled or
 * contextualised; the provider returns Promises so call sites read the same.
 */

import { act, fireEvent, render, screen } from "@testing-library/react";
import React, { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { FeedbackProvider, useFeedback } from "./Feedback";

function Harness() {
  const feedback = useFeedback();
  const [result, setResult] = useState("none");
  return (
    <div>
      <button
        type="button"
        onClick={async () => {
          const ok = await feedback.confirm({ title: "Delete this?", body: "It cannot be undone.", confirmLabel: "Delete", danger: true });
          setResult(`confirm:${ok}`);
        }}
      >
        Ask confirm
      </button>
      <button
        type="button"
        onClick={async () => {
          const value = await feedback.prompt({ title: "Why reject?", label: "Reason", required: true });
          setResult(`prompt:${value}`);
        }}
      >
        Ask reason
      </button>
      <button type="button" onClick={() => feedback.toast("Saved.", "success")}>
        Show toast
      </button>
      <output>{result}</output>
    </div>
  );
}

describe("FeedbackProvider", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("shows an in-app confirmation dialog instead of window.confirm", async () => {
    const native = vi.spyOn(window, "confirm");
    render(
      <FeedbackProvider>
        <Harness />
      </FeedbackProvider>
    );
    fireEvent.click(screen.getByRole("button", { name: "Ask confirm" }));
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
    expect(screen.getByText("Delete this?")).toBeInTheDocument();
    expect(screen.getByText("It cannot be undone.")).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    });
    expect(screen.getByText("confirm:true")).toBeInTheDocument();
    expect(native).not.toHaveBeenCalled();
  });

  it("resolves false when the confirmation is cancelled", async () => {
    render(
      <FeedbackProvider>
        <Harness />
      </FeedbackProvider>
    );
    fireEvent.click(screen.getByRole("button", { name: "Ask confirm" }));
    await screen.findByRole("dialog");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    });
    expect(screen.getByText("confirm:false")).toBeInTheDocument();
  });

  it("returns the typed reason from the prompt dialog and requires one", async () => {
    const native = vi.spyOn(window, "prompt");
    render(
      <FeedbackProvider>
        <Harness />
      </FeedbackProvider>
    );
    fireEvent.click(screen.getByRole("button", { name: "Ask reason" }));
    await screen.findByRole("dialog");
    expect(screen.getByRole("button", { name: "Confirm" })).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Reason"), { target: { value: "Outdated source" } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    });
    expect(screen.getByText("prompt:Outdated source")).toBeInTheDocument();
    expect(native).not.toHaveBeenCalled();
  });

  it("shows a toast and lets it be dismissed", async () => {
    render(
      <FeedbackProvider>
        <Harness />
      </FeedbackProvider>
    );
    fireEvent.click(screen.getByRole("button", { name: "Show toast" }));
    expect(await screen.findByText("Saved.")).toBeInTheDocument();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Dismiss notification" }));
    });
    expect(screen.queryByText("Saved.")).toBeNull();
  });
});
