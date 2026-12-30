# email-mcp

An MCP server that exposes IMAP/SMTP email operations (list accounts and folders,
read/move/delete emails, send mail) as tools for MCP clients.

## Quick start

```bash
pip install -r requirements.txt
cp .env.example email-mcp.env   # fill in real values
set -a; source email-mcp.env; set +a
python server.py
```

See `CLAUDE.md` for architecture and conventions.

## Deploying with remote-mcp-manager

This server is meant to run behind [remote-mcp-manager](https://github.com/Dasemu/remote-mcp-manager),
which builds it with Nixpacks (`nixpacks.toml`), runs it in a container and exposes it at an
authenticated `https://<your-domain>/mcp/<slug>` URL guarded by a bearer token.

1. In the manager, install from this repo's URL. It reads the variables from `.env.example`.
2. Fill in the required variables (`IMAP_HOST`, `SMTP_HOST` and `EMAIL_ACCOUNTS`). Leave `HOST`/`PORT` alone: the manager injects them.
3. Build, deploy, then point your MCP client at the manager's `/mcp/<slug>` URL with its token.

The server has **no authentication of its own**; never expose its port directly.
