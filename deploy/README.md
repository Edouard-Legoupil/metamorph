# Per-instance MCP deployment

Copies of the host units that give every knowledge base its own MCP server.
Install them once:

```bash
cp deploy/metamorph-kb-mcp@.container ~/.config/containers/systemd/
cp deploy/metamorph-kb-mcp-sync.service deploy/metamorph-kb-mcp-sync.path ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now metamorph-kb-mcp-sync.path
```

The application writes `instances/<slug>.env` (database name and port only);
the path unit runs `scripts/sync_kb_mcp.sh`, which starts or stops
`metamorph-kb-mcp@<slug>.service`. No credentials are written by the app, and
the app never calls systemd directly.
