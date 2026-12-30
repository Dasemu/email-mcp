# CLAUDE.md

## Overview
A single-file MCP (Model Context Protocol) server exposing IMAP/SMTP email operations
(list/read/move/delete emails, manage folders, send mail) as MCP tools over
streamable-http, for one or more configured email accounts.

## Commands
- Run locally: `python server.py` (requires env vars below; see `.env.example`).
- Install dependencies: `pip install -r requirements.txt`.
- Test: `python -m unittest discover -s tests` (stdlib unittest, SMTP/IMAP mocked). CI byte-compiles `server.py` and runs them.
- Lint/format: no linter/formatter configured yet.
- Build: none (plain Python script, deployed via Nixpacks — see `nixpacks.toml`).

## Architecture
Everything lives in `server.py`: env-based config, IMAP/SMTP helper functions, and
`@mcp.tool()`-decorated functions exposed to MCP clients. See `docs/` for any deeper
notes as they are added.

## Conventions
- Python 3, stdlib `imaplib`/`smtplib`/`email` for all mail access — no mail client
  framework.
- Tools return plain strings or JSON-serializable dicts/lists, never raw IMAP data.

## Workflow quirks
- `EMAIL_ACCOUNTS` is a JSON object mapping account (email address) to password; it is
  read from the environment, never from a committed file.

## Deployment
Deployed through [remote-mcp-manager](https://github.com/Dasemu/remote-mcp-manager), which builds it
with Nixpacks (`nixpacks.toml`: `python server.py`), injects `HOST`/`PORT` and proxies an
authenticated `/mcp/<slug>` URL. Not the LXC/systemd pattern. The server binds to `HOST`/`PORT`
(falling back to `BIND_HOST`/`BIND_PORT`) and speaks MCP over streamable-http; it has no auth of its own.

## Gotchas
- `purge_email` permanently deletes a message; there is no undo.
- Real credentials belong in `email-mcp.env` (gitignored), never in `.env.example` or
  in code.

## Git workflow

```
feat/* ─┐
fix/*  ─┴─► development ──(release PR)──► main
                            hotfix/* ───► main
```

- `main` holds released code; `development` is the integration branch and the default branch.
  Both are protected: no deletion, no force push, no direct commits. Changes land only through
  PRs with green CI.
- New work: branch from `development` as `feat/<topic>` or `fix/<topic>` and open the PR against
  `development`. This also applies to Claude Code worktrees and cloud sessions: never use
  `claude/*` or other prefixes, and never target `main` from a feature branch.
- Urgent production fix: branch from `main` as `hotfix/<topic>` and open the PR against `main`.
  CI merges `main` back into `development` afterwards.
- Release: PR from `development` to `main`, merged with a merge commit (no squash or rebase).
- Head branches are deleted automatically after the merge.
- CI (`.github/workflows/ci.yml`, job `ci`) runs lint, tests and build on every push to every
  branch and on every PR. It must pass before merging.
- Versioning is automatic (`.github/workflows/version.yml`), `X.Y.Z` starting at `1.0.0`:
  a merge into `development` bumps Z; `development` → `main` bumps Y and resets Z; `hotfix/*` →
  `main` bumps Z. Every bump on `main` is tagged `vX.Y.Z`. X is only bumped by hand, in a PR that
  edits the files listed in `.github/version-files`. Never change the version otherwise, and leave
  `version-bot` commits alone.
