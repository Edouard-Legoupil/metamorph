import React from "react";
import { Link } from "react-router-dom";

/**
 * Administration hub.
 *
 * Platform-level concerns — settings, system status, about — are not the same
 * job as curating one knowledge base. They live here, behind one entry point,
 * labelled as such.
 */

const SECTIONS = [
  {
    to: "/admin/settings",
    icon: "fa-sliders",
    title: "Settings",
    body: "Every deployment and knowledge-base setting, editable with validation and database persistence.",
  },
  {
    to: "/admin/system",
    icon: "fa-server",
    title: "System status",
    body: "Storage, model endpoints, provisioned instances and their databases.",
  },
  {
    to: "/about",
    icon: "fa-circle-info",
    title: "About",
    body: "What this system is, how the layers fit, and what each one is for.",
  },
];

export default function AdminHome() {
  return (
    <div>
      <header style={{ marginBottom: "var(--space-4)" }}>
        <h1 style={{ marginBottom: "var(--space-1)" }}>Administration</h1>
        <p style={{ margin: 0, color: "var(--color-text-secondary)", maxWidth: "var(--measure-prose)" }}>
          Platform-wide settings. Knowledge bases — their ontologies, documents, graph, and cards — are
          managed from <Link to="/kb">Knowledge bases</Link>, not from here.
        </p>
      </header>

      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(18rem, 1fr))", gap: "var(--space-3)" }}>
        {SECTIONS.map((section) => (
          <Link
            key={section.to}
            to={section.to}
            className="ds-card"
            style={{ marginBottom: 0, textDecoration: "none", color: "inherit" }}
          >
            <div style={{ display: "flex", gap: "var(--space-2)", alignItems: "flex-start" }}>
              <i
                className={`fa-solid ${section.icon}`}
                aria-hidden="true"
                style={{ color: "var(--color-brand)", marginTop: "0.2rem" }}
              />
              <div>
                <h2 className="ds-card__title">{section.title}</h2>
                <p className="ds-card__description">{section.body}</p>
              </div>
            </div>
          </Link>
        ))}
      </div>
    </div>
  );
}
