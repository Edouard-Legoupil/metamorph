/**
 * The upload control must become usable when a file is chosen.
 *
 * Regression: the button stayed greyed after selecting a file, so the only way to
 * upload was the API. The cause is the shape of what is stored: `e.target.files`
 * is a **live** `FileList` owned by the input element, and holding a reference to
 * it in state is not the same as holding the files. Once anything re-renders the
 * input — or the browser clears the selection — the list the state points at is
 * empty, and the button's `disabled` test reads "no files chosen" while the
 * filename sits visibly in the field.
 *
 * These tests mount the real panel with the API mocked, because the bug is in the
 * wiring between the input and the button, not in a pure function.
 */

import { act, fireEvent, render, screen } from "@testing-library/react";
import React from "react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const kbGet = vi.fn();
const kbPost = vi.fn();
const kbPatch = vi.fn();
const kbDelete = vi.fn();
const kbUploadWithProgress = vi.fn();
const kbDownload = vi.fn();

vi.mock("../kbApi", () => ({
  kbGet: (...args: any[]) => kbGet(...args),
  kbPost: (...args: any[]) => kbPost(...args),
  kbPatch: (...args: any[]) => kbPatch(...args),
  kbDelete: (...args: any[]) => kbDelete(...args),
  kbUploadWithProgress: (...args: any[]) => kbUploadWithProgress(...args),
  kbDownload: (...args: any[]) => kbDownload(...args),
  readFileText: vi.fn(),
  statusTone: () => "",
  shortHash: (value: string) => value,
  formatDate: (value: string) => value,
}));

import RegistryPanel from "./RegistryPanel";

const instance = {
  id: "kbi_test",
  name: "Test KB",
  slug: "test-kb",
  status: "active",
} as any;

function mockApi() {
  kbGet.mockImplementation((path: string) => {
    // Match the pathname, not the whole URL: the document list is paged and
    // sorted, so it arrives with a query string.
    const pathname = path.split("?")[0];
    if (pathname.endsWith("/sites")) return Promise.resolve({ sites: [], totals: null });
    if (pathname.endsWith("/documents")) return Promise.resolve({ documents: [], total: 0 });
    if (path.includes("/discovery-runs")) return Promise.resolve({ runs: [] });
    if (path.endsWith("/upload-limits"))
      return Promise.resolve({
        limits: {
          max_total_bytes: 8 * 1024 ** 3,
          max_file_bytes: 8 * 1024 ** 3,
          max_member_bytes: 2 * 1024 ** 3,
        },
      });
    return Promise.resolve({});
  });
}

async function renderSites(kind: "site" | "upload" = "upload") {
  mockApi();
  await act(async () => {
    render(
      <MemoryRouter>
        <RegistryPanel instance={instance} onChanged={async () => {}} view="sites" />
      </MemoryRouter>
    );
  });
  // Uploading is a kind of reference now, so the panel opens on Websites and the
  // file form lives behind the File dumps tab. The tests exercise the upload
  // form, so they select it the way a curator does.
  if (kind === "upload") {
    await act(async () => {
      fireEvent.click(screen.getByRole("tab", { name: /file uploads/i }));
    });
  }
}

function uploadButton(): HTMLButtonElement {
  return screen.getByRole("button", { name: /upload/i }) as HTMLButtonElement;
}

describe("the upload control", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("is clickable before a file is chosen, and says what is missing", async () => {
    /* A button that greys itself out for "no file chosen" gives no reason and
       cannot be clicked to ask. The report was "greyed and nothing happens":
       both halves of that are worse than an error message. */
    await renderSites();
    expect(uploadButton().disabled).toBe(false);

    await act(async () => {
      fireEvent.click(uploadButton());
    });
    expect(screen.getByText(/Choose at least one file first/i)).toBeTruthy();
    expect(kbUploadWithProgress).not.toHaveBeenCalled();
  });

  it("says plainly that no file is chosen yet", async () => {
    await renderSites();
    expect(screen.getByTestId("upload-selection").textContent).toMatch(/No file chosen/i);
  });

  it("becomes enabled once a file is chosen", async () => {
    await renderSites();
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    const file = new File(["hello"], "report.pdf", { type: "application/pdf" });

    await act(async () => {
      fireEvent.change(input, { target: { files: [file] } });
    });

    expect(uploadButton().disabled).toBe(false);
  });

  it("lists the files that are queued, so 'nothing happened' is visible", async () => {
    await renderSites();
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    await act(async () => {
      fireEvent.change(input, {
        target: { files: [new File(["a"], "a.pdf"), new File(["b"], "b.pdf")] },
      });
    });
    expect(uploadButton().textContent).toMatch(/2 file/);
    const selection = screen.getByTestId("upload-selection");
    expect(selection.textContent).toMatch(/a\.pdf/);
    expect(selection.textContent).toMatch(/b\.pdf/);
  });

  it("keeps the selection when the input re-renders", async () => {
    /* The live-FileList failure: a copy of the list survives a re-render, a
       reference to the input's own list does not. Typing in the source-name
       field is the simplest thing that re-renders the card. */
    await renderSites();
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    await act(async () => {
      fireEvent.change(input, { target: { files: [new File(["a"], "a.pdf")] } });
    });
    expect(uploadButton().disabled).toBe(false);

    const sourceName = screen.getByPlaceholderText(/Partner evaluations/i);
    await act(async () => {
      fireEvent.change(sourceName, { target: { value: "Batch one" } });
    });

    expect(uploadButton().disabled).toBe(false);
    expect(uploadButton().textContent).toMatch(/1 file/);
  });

  it("offers an explicit confirm action once a file is chosen", async () => {
    /* The report was "1 file(s) ready … but there is no button to confirm".
       The action must name itself, not just say "Upload". */
    await renderSites();
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    await act(async () => {
      fireEvent.change(input, { target: { files: [new File(["a"], "a.pdf")] } });
    });
    const confirm = screen.getByRole("button", { name: /create the source/i });
    expect(confirm).toBeTruthy();
    expect((confirm as HTMLButtonElement).disabled).toBe(false);
  });

  it("states the total size and the limit beside the confirm action", async () => {
    await renderSites();
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    await act(async () => {
      fireEvent.change(input, { target: { files: [new File(["a"], "a.pdf")] } });
    });
    expect(screen.getByText(/Sends .*limit 8/i)).toBeTruthy();
  });

  it("refuses a selection over the per-file limit before transferring it", async () => {
    /* A 5 GB zip once had to be uploaded for ten minutes before the server
       refused it, because the per-file limit was smaller than the total. */
    await renderSites();
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    const huge = new File(["a"], "shape_full.zip", { type: "application/zip" });
    Object.defineProperty(huge, "size", { value: 9 * 1024 ** 3 });

    await act(async () => {
      fireEvent.change(input, { target: { files: [huge] } });
    });

    const confirm = screen.getByRole("button", { name: /create the source/i }) as HTMLButtonElement;
    expect(confirm.disabled).toBe(true);
    expect(screen.getByRole("alert").textContent).toMatch(/over the 8/i);
    expect(kbUploadWithProgress).not.toHaveBeenCalled();
  });

  it("uploads the chosen files when pressed", async () => {
    await renderSites();
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    await act(async () => {
      fireEvent.change(input, { target: { files: [new File(["a"], "a.pdf")] } });
    });

    kbUploadWithProgress.mockResolvedValue({
      job_id: "kbj_1",
      files: ["a.pdf"],
      bytes_received: 1,
    });
    kbGet.mockImplementation((path: string) => {
      const pathname = path.split("?")[0];
      if (path.includes("/jobs/")) {
        return Promise.resolve({
          job: { status: "complete", stage: "finished", detail: { imported: 1 } },
        });
      }
      if (pathname.endsWith("/sites")) return Promise.resolve({ sites: [], totals: null });
      if (pathname.endsWith("/documents")) return Promise.resolve({ documents: [], total: 0 });
      if (path.includes("/discovery-runs")) return Promise.resolve({ runs: [] });
      return Promise.resolve({});
    });

    await act(async () => {
      fireEvent.click(uploadButton());
    });

    expect(kbUploadWithProgress).toHaveBeenCalledTimes(1);
    const [, form] = kbUploadWithProgress.mock.calls[0];
    expect(form).toBeInstanceOf(FormData);
    expect((form as FormData).getAll("files").length).toBe(1);
  });
});
