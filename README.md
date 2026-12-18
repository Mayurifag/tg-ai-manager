# Telegram AI Manager

A personal web app for managing several Telegram accounts through Telethon. Switch accounts in the sidebar or browse
their chats together. Everyone with web access can use all connected accounts.

- Set auto-read and reaction rules for chats and forum topics. Filter messages by sender username, regular
  expression, poll or service message. Choose Gemini or OpenAI Decisions to check for ads.
- Open **Brief** in a private conversation to build or update a summary of facts with source quotes. You can pause
  the scan, edit saved facts and ask Gemini for reply drafts. You decide what to send.
- Manage sticker packs, look for duplicates and turn a video clip into a sticker.
- Review actions and use debug mode to inspect events, simulate rules or run a manual Decisions check.

## Setup

1. Install Docker with Compose, Make and git-crypt.
2. Run `git-crypt unlock` with an authorized GPG key for the AI prompts. The published image includes the prompts.
3. Copy `.env.example` to `.env`. Open **API development tools** at [my.telegram.org](https://my.telegram.org),
   create an application and set `TG_API_ID` and `TG_API_HASH`. Keep the hash stable. It protects saved sessions.
4. Run `make`, open <http://localhost:8000> and scan the QR code in Telegram.

To try the app with automatic rules off, run `make preview` and open <http://localhost:14873>. This uses a separate
account database. Manual actions still affect Telegram. Stop it with `make preview-stop`.

### Optional AI features

Set `GEMINI_API_KEY` and `GEMINI_MODEL` for briefs, reply drafts and Gemini ad checks. Set `OPENAI_API_KEY` for
Decisions. These settings apply to all accounts. Decisions marks a message as an ad at 90% probability or higher.

Ad checks send message text or captions to the selected provider. Manual checks always use Decisions. Briefs and
drafts can send chat history and relevant saved facts to Gemini. The app masks ordinary email addresses in requests.
Names and other identifying details can remain.

SQLite stores account settings, rules, briefs and ad results. Results expire 30 days after each check. Existing results
without a timestamp get 30 days from the upgrade. Forgetting an account keeps its private profiles, facts and saved
quotes. Use **Clear AI memory** in the chat before removing the account to clear its AI memory. Valkey keeps
short-lived action and debug history.

## Production deployment

Keep the app port on loopback. Use a reverse proxy with external authentication, such as Tinyauth, for remote access.
The image includes Valkey. Use the same `.env` settings as above.

```yaml
services:
  tg-manager:
    image: ghcr.io/mayurifag/tg-ai-manager:latest
    ports:
      - "127.0.0.1:14123:8000"
    env_file: .env
    volumes:
      - ./tg_data:/app_data
```

`CACHE_MAX_SIZE_MB` sets the in-memory media cache limit per account (default 128 MiB). The cache holds previews and
avatars until eviction or restart. The app streams full videos and documents on demand.

## Auto-read reliability

- Live messages use a persistent MTProto connection, not Bot API webhooks.
- Reconnection clears Telethon 1.x's stale keepalive-ping state and explicitly requests update catch-up. This narrow
  workaround uses a private Telethon field; verify its behavior when upgrading Telethon.
- Every 10 seconds, a background task checks Telegram's actual unread state in batches for explicitly enabled auto-read
  chats. It reads only those approved chats/topics, up to the message ID returned by the server. Text, bot, poll,
  service-message and AI rules only mark a message read when it is the latest message and the only unread one.
  For regex and AI matches, the app checks that the message text still matches the text it classified.
  It retries inaccessible chats after five minutes, then increases the delay up to an hour.
- Transient read failures retain the newest pending message ID and retry with bounded exponential backoff. Telegram
  flood waits are respected.
- Health includes the write-worker state and reconnect count. Structured logs identify message arrival, queued reads,
  successful RPCs, and reconciliation using chat/message IDs and timings, without message contents or credentials.
- Auto-read cannot guarantee that a push notification never appears, nor force another device to refresh immediately.
  This service does not change online presence, notification settings, or mention/reaction notification preferences.

Telegram documents that passive channel/supergroup updates may be delayed or reduced: see
[Working with Updates](https://core.telegram.org/api/updates#subscribing-to-updates-of-channels-supergroups). The
batched unread-state check is a safety net, not a hard delivery SLA during network outages or Telegram rate limits.
Five-second checks were tested but triggered repeated `GetPeerDialogsRequest` flood waits; the ten-second interval
avoids that observed steady-state limit.

## Limitations and open reports

- Animated custom emoji reactions can appear as static thumbnails or fallback text.
- In a linked discussion group, **Autoreact** matches the sender Telegram shows for the message. If the sender is
  the channel, select the channel in the group rule. Selecting an individual author only matches their own messages.
- Reports of missed reactions in linked discussions, missed group reads, stale forum unread counts, slowdowns and
  jumps when loading older messages still need a live reproduction.

## Ideas

- Build a feed of useful channel posts with links to the originals.
- Answer questions across chat histories, possibly with local models.
- Improve long quotes, settings cards and the account sidebar.
- Evaluate WebP for cached images and show message context for deletions and reactions.
- Support separate web users with independent access to accounts.
