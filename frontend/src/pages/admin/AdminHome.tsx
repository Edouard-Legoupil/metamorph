import React from "react";
import { Link } from "react-router-dom";

/**
 * Administration hub.
 *
 * Platform-level concerns — people, teams, taxonomy, system status — are not the
 * same job as curating one knowledge base. They live here, behind one entry
 * point, labelled as such.
 *
 * The legacy single-tenant pipeline (websites, scraping, ingestion) no longer
 * has screens. Its capability is covered by an instance's reference sites and
 * candidate review, so it is not listed here.
 */

const SECTIONS = [
  {
    to: "/admin/users",
    icon: "fa-users",
    title: "Users",
    body: "Accounts, roles, and API keys. A user's key is what every request is attributed to.",
  },
  {
    to: "/admin/teams",
    icon: "fa-people-group",
    title: "Teams",
    body: "Groupings used for quotas and membership.",
  },
  {
    to: "/admin/taxonomy",
    icon: "fa-tags",
    title: "Taxonomy",
    body: "Topics. Knowledge-base ontology types live inside each instance, not here.",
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
