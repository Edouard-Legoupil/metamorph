import React, { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { resolveActiveInstance } from "./kb/activeInstance";

/**
 * /curate is the daily entry point: the review queue of the active instance.
 * It resolves the instance rather than duplicating the queue in a second place.
 */
export default function CurateRedirect() {
  const navigate = useNavigate();
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    (async () => {
      try {
        const instance = await resolveActiveInstance();
        navigate(instance ? `/kb/${instance.id}?tab=suggestions` : "/kb", { replace: true });
      } catch (err: any) {
        setError(err.message);
      }
    })();
  }, [navigate]);

  return (
    <div className="ds-skeleton" style={{ height: "6rem" }} role="status" aria-live="polite">
      {error ? `Cannot open the review queue: ${error}` : ""}
    </div>
  );
}
