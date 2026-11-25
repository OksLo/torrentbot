# Torrent Bot

Self-hosted media stack: a Telegram AI assistant that accepts natural language commands, magnet links, and torrent files, downloads them via qBittorrent, and serves the result over SMB (Windows/Mac file sharing) and Jellyfin (streaming). The bot is powered by Google Gemini and controls qBittorrent and Jellyfin via MCP tools.

## Services

| Service | Port | Purpose |
|---|---|---|
| qBittorrent Web UI | 8080 | Torrent client + management |
| Jellyfin | 8096 | Media streaming (browser, TV apps) |
| Samba | 445 | SMB file share for PCs |
| Telegram bot | — | AI assistant: natural language, magnet links, `.torrent` files, AceStream channels |
| AceStream | — | AceStream engine; streams channels to Jellyfin Live TV (internal only) |

## Prerequisites

- Docker and Docker Compose
- A Telegram bot token from [@BotFather](https://t.me/BotFather)
- A Google Gemini API key

## Deployment

**1. Clone the repository**

```bash
git clone https://github.com/OksLo/torrentbot.git
cd torrentbot
```

**2. Configure environment**

```bash
cp .env.example .env
```

Edit `.env` and fill in:

```
BOT_TOKEN=your_telegram_bot_token_here
QBIT_USERNAME=admin
QBIT_PASSWORD=change_me
JELLYFIN_USERNAME=admin
JELLYFIN_PASSWORD=change_me
GEMINI_API_KEY=your_gemini_api_key_here
MCP_HTTP_TOKEN=change_me
TZ=Europe/London
```

Optionally set `GEMINI_MODEL` to a comma-separated list of models in priority order (e.g. `gemini-2.5-pro,gemini-2.5-flash`). The bot tries them in order and skips models that have hit their rate limit for 8 hours. If every model is temporarily overloaded (e.g. `503 UNAVAILABLE`), the bot tells you it is waiting and retries with exponential backoff for about 2 minutes before giving up. Listing more than one model makes this less likely.

Optionally set `HISTORY_LIMIT` to control how many conversation turns are kept in SQLite and sent to the LLM (default: `20`).

Optionally set `QBIT_KEYWORDS` / `JELLYFIN_KEYWORDS` to comma-separated UTF-8 keyword lists that control which MCP tools are included in the LLM context per message. If only qBittorrent keywords are matched, only qBittorrent tools are sent; same for Jellyfin. If both or neither match, all tools are sent. If the model needs a tool that was left out (e.g. a torrent follow-up worded like a Jellyfin question), the bot automatically retries with all tools.

Optionally set `QBIT_DOWNLOAD_LIMIT` / `QBIT_UPLOAD_LIMIT` to cap qBittorrent's total download/upload speed in KiB/s (default: `0` = unlimited). Torrents stop seeding once they have uploaded `QBIT_MAX_RATIO` times what they downloaded (default: `2`). The `setup` service applies these on every `make up`; settings changed in the Web UI are overwritten on the next start.

**3. Start all services**

```bash
make up
```

**4. Wait for automatic setup to complete**

On first boot, a `setup` container starts automatically once qBittorrent and Jellyfin are healthy. It sets passwords, creates the Jellyfin admin account, adds the Downloads library, and applies qBittorrent speed/ratio limits and autorun. Watch progress with:

```bash
make logs
```

## Usage

Send your bot any natural language request — it uses Gemini AI with access to qBittorrent and Jellyfin tools. You can also send magnet links or `.torrent` files directly. Messages within one chat are answered in order, one at a time.

Examples:
- _"Show active downloads"_
- _"What's been added to Jellyfin recently?"_
- _"Update the metadata for Inception"_

## AceStream Live TV

The bot keeps a list of AceStream channels, and Jellyfin shows them under **Live TV → Channels**, where you can watch them. Manage the list with plain messages:

- _"Add channel Match TV acestream://0123456789abcdef0123456789abcdef01234567"_ (a bare 40-character content id works too; adding an existing name replaces it; names can't contain commas, since Jellyfin would cut them)
- _"Show channels"_
- _"Remove Match TV"_

The list is stored as an M3U playlist in `config/acestream/channels.m3u`. Setup registers it in Jellyfin as a Live TV tuner on first boot, and after each change the bot asks Jellyfin to refresh its guide, so changes show up within seconds. Streams go through the `acestream` container (`martinbjeldbak/acestream-http-proxy`), which only runs on amd64 hosts.

## Useful Commands

```bash
make up           # start all services (runs first-time setup automatically)
make down         # stop all services
make logs         # tail logs for all services
make bot-logs     # tail bot logs only
make restart-bot  # restart the bot container
make upgrade      # pull latest images and recreate services
```

## GPU Hardware Transcoding (Intel)

If the host has an Intel GPU (`/dev/dri` present), `make up` automatically enables VA-API hardware transcoding in Jellyfin — no manual configuration needed. The Makefile detects the GPU at startup and applies the overlay; on hosts without `/dev/dri` the stack runs normally.

## Connecting via SMB

The `downloads/` directory is shared as `\\<host-ip>\downloads` (read-only, no password required).

On every start the Samba container re-owns the share to UID/GID `1000` (`USERID`/`GROUPID`), matching qBittorrent's `PUID`/`PGID`. If you change one, change the other, or Samba will reset ownership of `downloads/` on each restart.

- **Windows**: open File Explorer → address bar → `\\<host-ip>\downloads`
- **macOS**: Finder → Go → Connect to Server → `smb://<host-ip>/downloads`

## Optional: Drive I/O throttling

You can limit qBittorrent's disk I/O using a small Compose override that applies blkio limits to the `qbittorrent` service.

File: `docker-compose.blkio.yml`

Environment variables (defaults shown):

- `QBIT_BLKIO_DRIVE` (default: `/dev/sda`)
- `QBIT_BLKIO_READ_BPS` (default: `20971520` — 20 MiB/s)
- `QBIT_BLKIO_WRITE_BPS` (default: `20971520` — 20 MiB/s)
- `QBIT_BLKIO_READ_IOPS` (default: `50`)
- `QBIT_BLKIO_WRITE_IOPS` (default: `50`)

Example: run with the override and custom limits

```bash
QBIT_BLKIO_DRIVE=/dev/nvme0n1 QBIT_BLKIO_BPS=104857600 QBIT_BLKIO_IOPS=200 \
	docker compose -f docker-compose.yml -f docker-compose.blkio.yml up -d
```

