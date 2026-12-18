# Canvas MCP

Ask Claude about your own Canvas courses: what's due, your grades, what an announcement said, or
what's on page 3 of a homework PDF.

A Chrome extension copies your Canvas data to a small server that you run, using the Canvas login
already in your browser. Claude reads it from the server. No Canvas access token is needed.

```
Canvas --> Chrome extension --> your server --> Claude
```

**Use it only with your own account.** Check your school's rules on automated access first. Course files
belong to the people who made them, so keep your copy private. This project isn't affiliated with
Instructure or Anthropic.

## What Claude can read
- Courses, current grades, syllabi and modules
- Assignments, with your submission status, scores and comments
- Announcements, calendar events and Canvas Pages
- PDF, Word, PowerPoint, text and code files up to 40 MB. PDF pages can also be viewed as images,
  because equations often come out garbled as text.

It can't change anything in Canvas.

## Set up

### 1. Run the server
You need Python 3.12 or newer.

Windows (PowerShell):
```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
.\.venv\Scripts\python -m canvas_mcp
```
Linux or macOS:
```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m canvas_mcp
```
The first run creates `.env` with two keys. Keep both private.
- `SYNC_KEY` is for the extension. It can only write.
- `MCP_KEY` is for Claude. It can only read.

Other settings are in `.env.example`.

### 2. Load the extension
1. Open `chrome://extensions` and turn on **Developer mode**.
2. Click **Load unpacked** and pick the `extension` folder.
3. Click the extension, then enter your Canvas address (like `yourschool.instructure.com`), the server
   address and your `SYNC_KEY`.

It syncs every 30 minutes while Chrome is open and you're signed in to Canvas. Files are checked every
6 hours, or when you press **Sync now**.

### 3. Connect Claude
**Claude Code on the same computer:** add this to `.mcp.json` in your project. Don't commit that file.
```json
{
  "mcpServers": {
    "canvas": {
      "type": "http",
      "url": "http://localhost:8787/mcp",
      "headers": { "Authorization": "Bearer YOUR_MCP_KEY" }
    }
  }
}
```
**claude.ai and the mobile app:** these need a public HTTPS address (next section). Add a custom connector
with `https://YOUR_ADDRESS/mcp`, choose **API key** as the sign-in method, and paste your `MCP_KEY`.
If you update the server and Claude doesn't see new tools, disconnect and reconnect the connector.

## Run it on an always-on Linux machine
Put the project in `~/canvas-mcp`, set it up as above, then run it as a user service:
```bash
mkdir -p ~/.config/systemd/user
cp deploy/canvas-mcp.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now canvas-mcp
loginctl enable-linger
```
It listens only on that machine. One way to give it a public address is
[Tailscale Funnel](https://tailscale.com/kb/1223/funnel):
```bash
tailscale funnel --bg 8787
```
Then set `PUBLIC_HOSTS` in `.env` to the host name it prints, and restart the service.

If the machine's Tailscale address already serves something else, `deploy/canvas-tailscale.service` runs a
second, separate Tailscale connection just for this server:
```bash
mkdir -p -m 700 ~/canvas-mcp/tailscale
cp deploy/canvas-tailscale.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now canvas-tailscale
TS="tailscale --socket=$HOME/canvas-mcp/tailscale/ts.sock"
$TS up --hostname=canvas
$TS funnel --bg 8787
```
To make it private again, run `funnel --https=443 off` with the same `tailscale` command.

Anyone with your `MCP_KEY` can read your Canvas data from a public address. To replace a key, delete its
line from `.env` and restart the server.

## Where your data is
In `data/` next to the server: `canvas.db` and `files/`. The extension sends it only to the server address
you enter. When you ask Claude something, the matching data goes to Claude. Your Canvas password and cookies
are never read.

## Tests
```bash
pip install -r requirements-dev.txt   # in the virtual environment
python -m pytest
node --test tests/sync.test.mjs
```

## License
MIT
