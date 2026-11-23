# Messages

Development uses the local Git checkout at `/var/www/multi_messenger`. The active local Docker
runtime currently uses a separate checkout at `/media/alex/rootfs/home/admin/multi_messenger` and
runtime data under `/media/alex/rootfs/home/admin/messages-runtime`, mounted into the containers as
`/workspace` and `/home/admin/messages-runtime`. Confirm the SSD mount before local runtime work;
the current Compose stack and its restart instructions are maintained in the workstation failover
configuration under the private Home runtime directory.

Personal Telegram assistant running through an authorized Telethon user session.
It replies autonomously to eligible one-to-one conversations while their category
is `unknown`, `friends`, or `recruiters`. Realtor contacts are excluded.

## Global switch

The Telegram profile bio controls the assistant:

- Bio equal to `free` (ignoring case and surrounding whitespace): OFF.
- Empty bio or ordinary bio text: ON.
- A valid `model=MODEL_ID effort=EFFORT` directive: ON and use that model for this Telegram account.
- An invalid `model=` directive: fail closed until it is corrected or removed.

If the profile cannot be read, the worker fails closed. Groups, channels, bots,
and Saved Messages are ignored. A new contact starts as `unknown`. The assistant
uses each new message and the conversation to assign `friends` or `recruiters`
when the relationship becomes clear. It assigns `realtors` only when a new
contact's first five incoming messages contain clear property, rental/sale, or
listing language in Russian, Ukrainian, or English. Existing dialogs are treated
as friends unless they already have an explicit category.

On the first Telegram worker startup after this policy is installed, each account's
current Telegram contact list is saved as its permanent baseline. The assistant does
not process, send AI replies to, or mark incoming messages as read for those
contacts, even if they are later removed from the contact list. People absent from
that baseline remain eligible for the existing reply rules. If the initial contact
list cannot be fetched, the worker does not start. Other channels are unaffected.

## Settings in Telegram

Send commands to **Saved Messages** from the same account running the assistant:

```text
/help
/model
/model gpt-5.6-luna
/category @username friends
/category @username recruiters
/category @username unknown
/category remove @username
/contacts
/contacts unknown
/contacts friends
/contacts recruiters
/dialogs
/dialogs 2
```

The `/model` selection and effort are stored per Telegram account in the protected
assistant database. A model directive in that account's bio overrides that
fallback for all its eligible private chats. For example:

```text
model=gpt-6-luna effort=low
model=opencode/big-pickle effort=medium
```

Supported bio models are `gpt-6-luna`, `gpt-6-sol`, `gpt-6.2-sol`,
`opencode/muse-spark-1.3-contributor-free`, `opencode/big-pickle`,
`opencode/mimo-v2.6-flash-free`, `opencode/nemotron-3.5-lightning-free`, and
`opencode/ling-3.0-flash-fin-free`. Codex models accept `low`, `medium`, `high`,
or `xhigh`; OpenCode models require `effort=medium` in the directive and use
the provider's default variant. With no directive, the saved `/model` choice is used.

Codex choices run through `codex exec`; OpenCode choices run through the
configured OpenCode CLI using its saved Console login. The worker creates a
private temporary copy of the OpenCode credential database, then uses the
built-in read-only `plan` agent from an empty temporary workspace. The temporary
home, credential copy, and session storage are removed when the request ends.
The selected model receives the current message and bounded same-chat context
to produce the reply.

New contacts can receive replies while their category remains `unknown`. Clear
recruiting or job opportunity conversations go to `recruiters`; clear personal
conversations go to `friends`. The assistant keeps evaluating later messages
until the category is clear. You can override a contact with `/category`.
Manual choices stay fixed.
Automatically classified friends can be promoted to recruiters if later
messages make the hiring context clear. The categories are separate in
`/contacts` and receive different model context.

An eligible incoming private text or caption that ends with an ASCII comma
(ignoring trailing whitespace) receives no text reply; the assistant reacts to
that message with 🙈. Quiet hours, contact exclusions, and Telegram reply gates
still apply.

## Calendar

Google Calendar is used for availability checks and agreed meeting events. The
assistant checks free/busy before saying a time is available. When asked when
Alexey is free, it reuses a date established in recent chat context and offers
up to three calendar-verified slots between 09:00 and 22:00 local time for that
day. For any request about a meeting or Alexey's convenient time, never propose
or confirm a time earlier than two hours after the conversation message was
received; use the message timestamp as the reference and check the calendar
before proposing a slot. This two-hour minimum applies even when the other
person asks to start immediately. It creates a private event
only when the conversation clearly confirms a meeting; event
creation is idempotent per incoming Telegram message. It does not invite
attendees or disclose other event details. Default duration is 60 minutes for
friends and 30 minutes for recruiters when none was specified.
If Calendar is not authorized, a check fails, or the requested time is busy,
the worker will not confirm that meeting time. Recent context is fetched
directly from Telegram so dates such as “today” carry across turns.

1. Reuse the existing Desktop OAuth client at
   `/home/alex/.ai/home/.local/mail/oauth-client.json`, or create a Desktop app
   client in Google Cloud Console with Calendar API enabled.
2. Copy the client JSON to
   `/home/admin/messages-runtime/google-calendar/client_secret.json` and set
   permissions to `600`. The existing home-workspace tokens are read-only and
   need fresh consent for the assistant's scopes; do not copy them as the bot's
   Calendar token.
3. Start an SSH port forward from your workstation:
   `ssh -L 8765:localhost:8765 admin@192.168.31.46`
4. In another SSH session, run `messages-calendar-auth`. Open the printed link
   in a browser and complete consent. The refresh token is saved outside Git
   with permissions `600`.

The OAuth request uses `calendar.events.freebusy` and `calendar.events.owned`.
The free/busy scope checks availability without exposing event details. Google
classifies `calendar.events.owned` as sensitive: it permits viewing, creating,
changing, and deleting events on calendars the authorizing user owns, not only
events created by this assistant. The assistant uses event details to match an
existing contact meeting and avoid duplicate bookings; it creates a private
event only after clear agreement. The broader `calendar.events.readonly` scope
is not requested. Keep the Google Auth Platform Data Access list aligned with
these two scopes and provide a scope-use justification and demo video for
verification.

The provider token is not required for ordinary Telegram replies; meeting times
cannot be confirmed until Calendar is connected and a free/busy check succeeds.
Read-only Calendar tokens used by other local tools do not provide these scopes;
they cannot authorize free/busy checks or event creation for this assistant.

## Runtime configuration

In the active local deployment, shared settings live in
`/media/alex/rootfs/home/admin/messages-runtime/messages.env`; Telegram API
credentials live in the matching `accounts/<account>.env` file. Containers see
these under `/home/admin/messages-runtime`. The assistant reads the account
settings selected by `TELEGRAM_ACCOUNT_ID` (default `personal`). Set these
variables in protected runtime storage, never in Git:

```dotenv
CODEX_BINARY=/home/admin/.codex/packages/standalone/current/bin/codex
CODEX_HOME=/home/admin/.codex
CODEX_MODELS=gpt-5.6-luna,gpt-5.6-terra,gpt-5.6-sol
CODEX_MODEL=gpt-5.6-luna
OPENCODE_BINARY=/home/admin/.opencode/bin/opencode
OPENCODE_AUTH_FILE=/home/admin/.local/share/opencode/auth.json
OPENCODE_DATA_DATABASE=/home/admin/.local/share/opencode/opencode.db
```

OpenCode models run through the installed OpenCode CLI using its saved Console
credentials. Each request receives a private temporary copy of the OpenCode
credential database and runs with OpenCode's built-in read-only `plan` agent
from an empty temporary working directory. A separate Zen API key is not used.

Personal replies in Telegram, Djinni, and LinkedIn use the same first-person
voice rules, including calendar composition, language correction, and rephrasing.
Unsupported personal facts are omitted from replies, while the missing question can be queued privately for Alexey. Replies must not describe what a resume, profile, or internal context
contains or lacks. A conservative output check repairs recognized source
commentary and third-person owner descriptions once; if that repair fails, it
suppresses the invalid draft. Requested
CV links and confirmed personal facts remain allowed.

To send missing factual questions to Alexey, set the BotFather token for
`@learnDataBot` as `LEARNING_BOT_TOKEN` in the shared runtime env file and keep
that file owner-readable
only (`chmod 600`). No channel-admin rights are needed. Alexey must send `/start`
to `@learnDataBot` from one of the assistant's two owned Telegram accounts.
Only the `personal` worker polls Bot API updates; it accepts replies from those
registered account IDs and writes answers to the protected Job Apply YAML.
Never put the token in Git, chat, or logs.

## Job Apply recruiter reply API

Job Apply can request a prepared recruiter reply after it discovers a new Djinni
or LinkedIn message. This service does not poll either platform or send messages there; Job Apply
owns browser authentication, delivery, and retry state. The API accepts only
configured profile IDs whose YAML declares the configured Alexey persona. The
default allowlist contains `lesiuk.alexey@gmail.com` and
`lesuk.aleksey@gmail.com`; `values` remain profile-specific, while shareable
learned answers are merged only for matching non-empty persona IDs.

Set `REPLY_API_TOKEN` (at least 32 random characters), `REPLY_API_HOST`,
`REPLY_API_PORT`, and, when needed, the JSON `JOB_APPLY_PROFILES` mapping in
the shared runtime env file. Give the same token to Job Apply
through its protected runtime configuration; do not put it in Git or logs.
The API binds to the private host interface and requires a Bearer token. Keep
port 8095 off public ingress.

The active local Compose service `messages-reply-api` shares the protected
assistant database with the Telegram workers. Those workers continue to
deliver queued owner questions through `@learnDataBot` and save the answer to
the selected profile YAML under the shared file lock.

### API contract v1

`POST /v1/djinni/replies` and `POST /v1/linkedin/replies` accept
`Authorization: Bearer <token>` and the same JSON schema:

```json
{
  "profile_id": "lesiuk.alexey@gmail.com",
  "persona_id": "alexey-lesiuk",
  "thread_id": "thread-id",
  "message_id": "message-id",
  "recruiter_name": "Recruiter",
  "incoming_speaker": "recruiter",
  "vacancy_context": "Backend engineer role",
  "history": [
    {"speaker": "recruiter", "text": "Are you available for an interview?"},
    {"speaker": "candidate", "text": "Yes, what time works?"}
  ],
  "incoming_message": "Could we meet tomorrow at 15:00?"
}
```

History is required and may contain up to 100 recruiter/candidate turns, oldest first.
Include every available turn from the thread; the API passes this conversation context
to the reply model. Set `incoming_speaker` to `candidate` when the latest thread message
was sent by Alexey; the API stores a `no_reply` decision and skips reply generation. The
field defaults to `recruiter` for older callers, so integrations should pass the actual
sender to suppress replies to Alexey's own latest message. The HTTP request size limit still applies. Repeated profile/thread/
message keys return the saved decision; reusing a key with different content is
rejected. A successful response includes `version`, `outcome` (`reply`,
`owner_attention`, or `no_reply`), `reply_text`,
`learning_question_queued`, and `calendar_status`. Retryable service errors use
HTTP 503 with `retryable: true`; Job Apply retains the message and uses its
existing fallback notification. API logs and audit records do not include
message text. Calendar events are created only after a confirmed agreement and
a successful availability check; no event details are returned to Job Apply.

Copy the derived style profile to
`/home/admin/messages-runtime/profiles/communication-style.md` with permissions
`600`. The worker reads chat history from the existing account-separated MySQL
export and keeps categories, model selection, idempotency state, and audit
records in `/home/admin/messages-runtime/assistant.sqlite3`.

The active workstation runtime uses Docker Compose services `messages-personal` and
`messages-personal2`. Restart them after updating mounted source or the protected environment
file; add another account only when its bio and contact categories are configured independently.

## History export

To refresh account history for response context, use:

```bash
messages-export --account personal
```

To print the latest exported messages for one contact, select the Telegram
account explicitly:

```bash
messages-history --account personal --username a_oleksiy --limit 30
```

The username may include `@`; the default limit is 30 and the maximum is 500.
This command reads only the selected account's exported database rows and does
not contact Telegram. Message text is printed to the terminal, so use it only
in a private shell.

The exporter stores text and message metadata only. It skips media files,
groups, channels, bots, deleted users, and Saved Messages.

## Safety and data handling

- Never commit API keys, Telegram sessions, login codes, OAuth files, OAuth
  tokens, or private chat exports.
- Do not use the account for mass messaging, unsolicited outreach, or
  rate-limit evasion.
- Check calendar availability without exposing event titles or details.
- Keep raw private chat exports in protected runtime storage only.

## Gmail recruiter replies

The Gmail worker is configured for `lesiuk.alexey@gmail.com`. It reads incoming
inbox messages. The first scan is limited to the 20 most recent inbox messages. It
analyzes message text and conversation context and automatically replies to direct
recruiting conversations; unrelated mail, automated mail, newsletters, and
uncertain classifications are skipped. It leaves messages in the inbox and does
not mark them read. Gmail replies use the same recruiter profile, language,
learning-question and calendar rules as other recruiter channels. The worker
reads email text but does not download attachments. Messages are sent to the
sender or the message's Reply-To address, without copying other recipients.

Gmail access is separate from Calendar access. Set up the Gmail API in the
Google Cloud project for the existing Desktop OAuth client. Gmail read access
requires the restricted `gmail.readonly` scope; sending uses `gmail.send`. Grant
both scopes for the correct Google account. The worker checks the account
address before processing messages. Google's requirements for restricted scopes
may apply to the OAuth app.

1. In protected runtime storage, copy the Desktop OAuth client JSON to
   `/home/admin/messages-runtime/gmail/client_secret.json` and set mode `600`.
2. If authorizing over SSH, forward port 8766 (for example,
   `ssh -L 8766:localhost:8766 admin@192.168.31.46`). Run
   `messages-gmail-auth` on the runtime host, open its URL locally, and sign in
   to `lesiuk.alexey@gmail.com`. The token is saved with mode `600`.
3. Install the updated package and start `messages-gmail` as a persistent
   service. `deploy/messages-gmail.service` is a systemd example; the active
   Docker failover deployment can add `deploy/compose.gmail.yaml` to the existing
   Compose files; it uses the same protected runtime, profile, model credentials
   and Calendar mounts as `messages-reply-api`.
   `GMAIL_RUNTIME_DIR` selects the protected token and state directory.

The deployed worker checks inbox messages hourly from 09:00 through 19:00 inclusive, daily, Europe/Kyiv
using `deploy/messages-gmail.cron` and the oneshot systemd service. Each run
processes one scan and exits (`python -m messages.gmail --once`). The service
is disabled at boot so cron controls its schedule. The first scan includes at most
the 20 most recent inbox messages; subsequent scans fetch all newly added messages
using a Gmail history checkpoint persisted with the processing queue. Restarts
resume that checkpoint rather than scanning older mail. If Gmail expires the
history checkpoint, the worker logs the scan failure and preserves it for operator
recovery rather than automatically replying to old mail. It answers only when the latest message in the
conversation is incoming and needs a reply. It stores message IDs and
processing state, not email contents, in `state.sqlite3`. The shared reply
service database stores prepared replies and learning state. Only one Gmail
worker may use the state directory at once. Before sending, it rechecks that the
incoming message remains the newest in the thread. If the network fails during
sending, it checks Sent Mail for the deterministic Message-ID; it does not send
again while the outcome is unknown, because that could duplicate a reply.
Messages in this unresolved state require operator investigation. Raw message
text, OAuth credentials and tokens must not be placed in Git or logs.

After each confirmed Gmail reply, the worker sends an owner notification through
`@NotificationFastBot` with the mailbox, recipient, subject and the full text of the sent reply.
The reply is fetched from Sent Mail using its deterministic Message-ID; long
notifications are split into Telegram messages without truncation. Its protected `GMAIL_RUNTIME_DIR/notification.json` contains `token` and
`chat_id`; the worker verifies the bot identity. Notifications have a persistent
outbox independent of email delivery. Ambiguous Telegram sends are retained as
`sending` for operator investigation and are not automatically repeated.
