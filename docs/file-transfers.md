# File transfers (MCP files extension)

`file_transfer.py` implements the experimental `io.modelcontextprotocol/files` extension on top of `mcp` 2.4. The server advertises `upload` in `capabilities.extensions`.

- `send_email_with_file(account, to, subject, attachment, ...)`: sends a mail with a file the user attached in Claude. The first call returns an `input_required` result with an upload target (`$MCP_PUBLIC_URL/files/<random id>`, `PUT`, `credentials: "omit"`); the second call (with `requestState`) checks the staged file and sends the mail. One attachment per call (up to `MAX_ATTACHMENT_MB`); use `send_email` with `attachments` for several or for url/base64 sources.
- `fetch_attachment(account, folder, uid, filename)`: hands a received attachment to the user as a file download, without base64. `get_attachment` remains the fallback.
- `GET`/`PUT /files/<id>` are the only HTTP routes besides `/mcp`. The id is the credential (random, uploads are single use, one hour). remote-mcp-manager forwards exactly that path.
- Config: `MCP_PUBLIC_URL` (set by the manager; the public `https://host` when standalone) and optional `FILE_STAGING_DIR` (default `$TMPDIR/mcp-files`).
- Claude only transfers files for connectors added from its Connectors Directory whose file hosts Anthropic approved.

## Link-based transfers (no extension, no approval)

Claude only uses the extension above for connectors from its directory with approved hosts. Every other client can use plain URLs through the same staging area:

- `create_upload_url()` returns a one-shot `upload_url` (an hour, up to `MAX_ATTACHMENT_MB`) and an `upload_id`. The caller sends the file with `curl -sf -X PUT --data-binary @FILE '<upload_url>'` and passes `{"upload_id": "...", "filename": "..."}` as an attachment of `send_email`/`reply_email`.
- `get_attachment_url(account, folder, uid, filename)` returns a one-hour `download_url` for a received attachment.
- They need `MCP_PUBLIC_URL` (the manager injects it) and the manager's `/mcp/<slug>/files/<id>` route; the random id is the credential.
