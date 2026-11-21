# WhatsApp MCP extension

This directory contains the Go bridge and the Python MCP server from the
[AlexFspb WhatsApp MCP fork](https://github.com/AlexFspb/whatsapp-mcp/tree/e6a3514567637fe03d482713c2e7659a54708167)
with the tested on-demand history changes. See the included MIT license.

The extension runs as a separate MCP server. The Windows Telegram settings app
displays the local WhatsApp bridge status on its WhatsApp tab. It queries
`127.0.0.1:8081/api/status`.

Build and test the bridge from `whatsapp-bridge` with Go 1.25 or newer.
For Windows, set `CGO_ENABLED=0`, then run `go test ./...` and
`go build -o whatsapp-bridge.exe .`.

Run `uv sync --locked` in `whatsapp-mcp-server` to prepare its Python
environment. To run its tests with the installed development dependencies, use
`uv run --locked pytest -c pyproject.toml` from that directory.

The MCP tool `request_chat_history` asks a linked phone for older messages in a
single chat. Messages arrive asynchronously. Use `list_messages` to check each
batch. WhatsApp determines which messages it returns.

The review branch uses the existing WhatsApp installation for its status
check. Packaging, client configuration migration and shared service controls
are planned for the installer after review.
