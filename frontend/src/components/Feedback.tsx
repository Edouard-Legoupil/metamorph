import React, { createContext, useCallback, useContext, useMemo, useRef, useState } from "react";
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from "./ui/dialog";

/**
 * One feedback surface for confirmation, required reasons and lightweight
 * success messages.
 *
 * Browser `confirm`/`prompt` popups can't be styled, carry no context and are
 * skipped by assistive technology. These dialogs use the design-system modal
 * and return a Promise, so call sites read like the native calls they replace:
 *
 *   if (!(await confirm({ title: "Delete?", body: "…", danger: true }))) return;
 *   const reason = await prompt({ title: "Why?", label: "Reason" });
 *
 * Components rendered outside the provider (isolated tests, story mounts) fall
 * back to the native calls so nothing depends on the provider being present.
 */

export interface ConfirmOptions {
  title: string;
  body?: React.ReactNode;
  confirmLabel?: string;
  cancelLabel?: string;
  danger?: boolean;
}

export interface PromptOptions {
  title: string;
  body?: React.ReactNode;
  label: string;
  placeholder?: string;
  defaultValue?: string;
  confirmLabel?: string;
  cancelLabel?: string;
  required?: boolean;
  multiline?: boolean;
}

export type ToastTone = "success" | "info" | "warning" | "danger";

export interface FeedbackValue {
  confirm: (options: ConfirmOptions) => Promise<boolean>;
  prompt: (options: PromptOptions) => Promise<string | null>;
  toast: (message: string, tone?: ToastTone) => void;
}

const FeedbackContext = createContext<FeedbackValue | null>(null);

const nativeFallback: FeedbackValue = {
  confirm: async (options) => window.confirm(`${options.title}${options.body ? `\n\n${String(options.body)}` : ""}`),
  prompt: async (options) => window.prompt(`${options.title}\n${options.label}`, options.defaultValue ?? ""),
  toast: () => undefined,
};

export function useFeedback(): FeedbackValue {
  return useContext(FeedbackContext) ?? nativeFallback;
}

interface ToastItem {
  id: number;
  message: string;
  tone: ToastTone;
}

export function FeedbackProvider({ children }: { children: React.ReactNode }) {
  const [confirmState, setConfirmState] = useState<{
    options: ConfirmOptions;
    resolve: (value: boolean) => void;
  } | null>(null);
  const [promptState, setPromptState] = useState<{
    options: PromptOptions;
    resolve: (value: string | null) => void;
  } | null>(null);
  const [promptValue, setPromptValue] = useState("");
  const [toasts, setToasts] = useState<ToastItem[]>([]);
  const toastId = useRef(0);

  const confirm = useCallback(
    (options: ConfirmOptions) =>
      new Promise<boolean>((resolve) => {
        setConfirmState({ options, resolve });
      }),
    []
  );

  const prompt = useCallback(
    (options: PromptOptions) =>
      new Promise<string | null>((resolve) => {
        setPromptValue(options.defaultValue ?? "");
        setPromptState({ options, resolve });
      }),
    []
  );

  const toast = useCallback((message: string, tone: ToastTone = "success") => {
    toastId.current += 1;
    const id = toastId.current;
    setToasts((current) => [...current.slice(-2), { id, message, tone }]);
    window.setTimeout(() => {
      setToasts((current) => current.filter((item) => item.id !== id));
    }, 5000);
  }, []);

  const value = useMemo<FeedbackValue>(() => ({ confirm, prompt, toast }), [confirm, prompt, toast]);

  const finishConfirm = (result: boolean) => {
    confirmState?.resolve(result);
    setConfirmState(null);
  };

  const finishPrompt = (result: string | null) => {
    promptState?.resolve(result);
    setPromptState(null);
  };

  const submitPrompt = () => {
    const options = promptState?.options;
    if (!options) return;
    const value = promptValue.trim();
    if (options.required && !value) return;
    finishPrompt(options.required ? value : promptValue);
  };

  return (
    <FeedbackContext.Provider value={value}>
      {children}

      <Dialog
        open={confirmState !== null}
        onOpenChange={(open) => {
          if (!open) finishConfirm(false);
        }}
      >
        <DialogContent aria-label={confirmState?.options.title || "Confirm"}>
          {confirmState && (
            <>
              <DialogHeader>
                <DialogTitle>{confirmState.options.title}</DialogTitle>
                {confirmState.options.body && (
                  <div style={{ color: "var(--color-text-secondary)" }}>{confirmState.options.body}</div>
                )}
              </DialogHeader>
              <DialogFooter>
                <button
                  type="button"
                  className="ds-btn ds-btn--ghost"
                  onClick={() => finishConfirm(false)}
                >
                  {confirmState.options.cancelLabel || "Cancel"}
                </button>
                <button
                  type="button"
                  className={`ds-btn ${confirmState.options.danger ? "ds-btn--danger" : "ds-btn--primary"}`}
                  onClick={() => finishConfirm(true)}
                >
                  {confirmState.options.confirmLabel || "Confirm"}
                </button>
              </DialogFooter>
            </>
          )}
        </DialogContent>
      </Dialog>

      <Dialog
        open={promptState !== null}
        onOpenChange={(open) => {
          if (!open) finishPrompt(null);
        }}
      >
        <DialogContent aria-label={promptState?.options.title || "Enter a value"}>
          {promptState && (
            <form
              onSubmit={(event) => {
                event.preventDefault();
                submitPrompt();
              }}
            >
              <DialogHeader>
                <DialogTitle>{promptState.options.title}</DialogTitle>
                {promptState.options.body && (
                  <div style={{ color: "var(--color-text-secondary)" }}>{promptState.options.body}</div>
                )}
              </DialogHeader>
              <div className="ds-field">
                <label htmlFor="feedback-prompt-input">{promptState.options.label}</label>
                {promptState.options.multiline ? (
                  <textarea
                    id="feedback-prompt-input"
                    className="ds-textarea"
                    rows={4}
                    autoFocus
                    value={promptValue}
                    placeholder={promptState.options.placeholder}
                    onChange={(event) => setPromptValue(event.target.value)}
                  />
                ) : (
                  <input
                    id="feedback-prompt-input"
                    autoFocus
                    value={promptValue}
                    placeholder={promptState.options.placeholder}
                    onChange={(event) => setPromptValue(event.target.value)}
                  />
                )}
              </div>
              <DialogFooter>
                <button type="button" className="ds-btn ds-btn--ghost" onClick={() => finishPrompt(null)}>
                  {promptState.options.cancelLabel || "Cancel"}
                </button>
                <button
                  type="submit"
                  className="ds-btn ds-btn--primary"
                  disabled={promptState.options.required && !promptValue.trim()}
                >
                  {promptState.options.confirmLabel || "Confirm"}
                </button>
              </DialogFooter>
            </form>
          )}
        </DialogContent>
      </Dialog>

      {toasts.length > 0 && (
        <div className="ds-toast-region" role="status" aria-live="polite">
          {toasts.map((item) => (
            <div key={item.id} className={`ds-toast ds-toast--${item.tone}`}>
              <span>{item.message}</span>
              <button
                type="button"
                className="ds-btn ds-btn--ghost ds-btn--sm"
                aria-label="Dismiss notification"
                onClick={() => setToasts((current) => current.filter((toastItem) => toastItem.id !== item.id))}
              >
                <i className="fa-solid fa-xmark" aria-hidden="true" />
              </button>
            </div>
          ))}
        </div>
      )}
    </FeedbackContext.Provider>
  );
}
