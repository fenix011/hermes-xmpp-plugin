# Hermes XMPP/Jabber plugin

Third-party XMPP/Jabber gateway platform plugin for Hermes Agent.

This packages the work from the upstream Hermes Agent XMPP PRs as an optional
user plugin so self-hosters can use XMPP now instead of waiting for the core PR
to land. It supports:

- 1:1 XMPP chats
- MUC group rooms
- mandatory STARTTLS to the XMPP server
- XEP-0085 typing indicators
- XEP-0363 HTTP file upload for media/files
- XEP-0004 data forms (e.g., clarify prompts)
- XEP-0050 ad-hoc commands
- XEP-0394 message markup (bold, code, lists)
- XEP-0461 threaded message replies
- XEP-0444 message reactions (e.g., 👀/✅/❌ for processing status)
- XEP-0447 stateless file sharing for voice messages
- OMEMO end-to-end encryption (optional, needs slixmpp-omemo)
- cron and `send_message` delivery through a standalone sender hook
- Hermes platform plugin registration via `ctx.register_platform(...)`

Traffic is encrypted to your XMPP server with TLS. When OMEMO is enabled and
slixmpp-omemo is installed, 1:1 messages are also end-to-end encrypted so the
server cannot read content. MUC OMEMO support depends on client/device
availability.

## Credits

Most adapter code is derived from Eric Lars Lee's upstream PR #17469. Mibay's
PR #3105 is credited for earlier XMPP/OMEMO exploration. See `ATTRIBUTION.md`
for the full credit note. This repo exists because waiting is annoying, not
because the packager wants credit for other people's work. Tiny open-source goblin
energy, responsibly attributed.

## Install

From the Hermes profile you want to use:

```bash
cd ~/.hermes/plugins
git clone https://github.com/fastfinge/hermes-xmpp-plugin.git
uv pip install --python ~/.hermes/hermes-agent/venv/bin/python -r ~/.hermes/plugins/hermes-xmpp-plugin/requirements.txt
hermes config set plugins.enabled '["hermes-xmpp-plugin"]'
```

If you run Hermes from a different checkout/venv, install requirements into that
Python environment instead.

Restart the gateway after installing or changing env vars:

```bash
hermes gateway restart
```

## Configure with env vars

Add these to `~/.hermes/.env` for the active profile:

```env
XMPP_JID=hermes@example.org
XMPP_PASSWORD=your-password
XMPP_ALLOWED_USERS=sam@example.org
# Optional:
XMPP_HOST=example.org
XMPP_PORT=5222
XMPP_MUC_ROOMS=room@conference.example.org/hermes
XMPP_MUC_NICK=hermes
XMPP_HOME_CHANNEL=sam@example.org
```

`XMPP_ALLOWED_USERS` uses bare JIDs. MUC access is gated by room membership: if
the bot joins a room listed in `XMPP_MUC_ROOMS`, messages in that room are accepted.
For quick local testing only, set `XMPP_ALLOW_ALL_USERS=true`.

## Configure with config.yaml

You can also use config.yaml:

```yaml
plugins:
  enabled:
    - hermes-xmpp-plugin

xmpp:
  enabled: true
  jid: hermes@example.org
  password: ${XMPP_PASSWORD}
  allowed_users:
    - sam@example.org
  muc_rooms:
    - room@conference.example.org/hermes
  home_channel: sam@example.org
```

Env vars win when both are set.

## OMEMO end-to-end encryption (optional)

Install the extra dependencies:

```bash
uv pip install --python ~/.hermes/hermes-agent/venv/bin/python slixmpp-omemo omemo
```

Then set in `~/.hermes/.env`:

```env
XMPP_OMEMO_ENABLED=true
# Optional — defaults to ~/.hermes/xmpp_omemo.json
XMPP_OMEMO_STORAGE_PATH=/home/fastfinge/.hermes/xmpp_omemo.json
```

Or in `config.yaml`:

```yaml
xmpp:
  omemo_enabled: true
  omemo_storage_path: /home/fastfinge/.hermes/xmpp_omemo.json
```

On first connect, the adapter generates an OMEMO device key and publishes it to
the server. This may take a few seconds — the adapter waits for initialization
before sending encrypted messages. If the recipient hasn't published device keys
yet, messages fall back to plaintext (with a log warning).

MUC OMEMO is supported when all participants have compatible devices, but group
encryption reliability varies by client. 1:1 encryption is the primary use case.

## Multiple JIDs in one gateway

One gateway process can log in as several JIDs at once. The adapter runs a
separate slixmpp client per account, and a reply always leaves from the JID the
user actually messaged.

Three ways to configure extra accounts — use whichever fits your setup:

**Numbered env vars** (easiest in `.env`):

```env
XMPP_JID=hermes@example.org
XMPP_PASSWORD=first-password

XMPP_JID_2=hermes-support@example.org
XMPP_PASSWORD_2=second-password
XMPP_MUC_ROOMS_2=support@conference.example.org
XMPP_ALLOWED_USERS_2=sam@example.org,mom@example.org
```

Every per-account key is optional except the JID and password:
`XMPP_HOST_N`, `XMPP_PORT_N`, `XMPP_MUC_ROOMS_N`, `XMPP_MUC_NICK_N`,
`XMPP_ALLOWED_USERS_N`, `XMPP_ALLOW_ALL_USERS_N`, `XMPP_OMEMO_ENABLED_N`,
`XMPP_OMEMO_STORAGE_PATH_N`. Anything you leave out is inherited from the
primary account's setting.

**A JSON array** in `XMPP_ACCOUNTS` (useful when passwords contain commas):

```env
XMPP_ACCOUNTS=[{"jid":"a@example.org","password":"pw1"},{"jid":"b@example.org","password":"pw2"}]
```

**config.yaml**:

```yaml
xmpp:
  enabled: true
  jid: hermes@example.org
  password: ${XMPP_PASSWORD}
  allowed_users:
    - sam@example.org
  accounts:
    - jid: hermes-support@example.org
      password_env: XMPP_SUPPORT_PASSWORD   # or `password:` inline
      muc_rooms:
        - support@conference.example.org
      allowed_users:
        - mom@example.org
```

`password_env` names an environment variable to read the password from, so
secrets can stay out of config.yaml.

### How multiple accounts behave

- **Each bot JID gets its own Hermes session.** With more than one account
  configured, chat ids handed to Hermes are qualified with the account that
  received the message (`hermes-support@example.org::sam@example.org`), so one
  person messaging two of your bots gets two separate conversations rather than
  one shared thread. Replies leave from the JID in the prefix. Single-account
  setups keep bare chat ids exactly as before.
- **One account failing does not take the gateway down.** A bad password on one
  JID is logged as an error; the other accounts stay connected. The platform is
  only marked failed when *every* account fails.
- **MUC rooms are owned by one account.** If two accounts list the same room,
  only the first one configured joins it, so a room message is never handled or
  answered twice.
- **Accounts never talk to each other.** Messages from any of your own JIDs are
  ignored, so two Hermes accounts can't get stuck in a reply loop.
- **OMEMO storage is per account.** Device keys belong to a JID, so each account
  gets its own storage file (`xmpp_omemo.bot2_example_org.json` next to the
  primary one) unless you set `XMPP_OMEMO_STORAGE_PATH_N` explicitly.
- **Nicknames default per account.** An extra account joins MUC rooms as its own
  localpart instead of `hermes`, so two of your JIDs don't collide on a nick.
- **Allow-lists can be per account.** `allowed_users` on an account replaces the
  global list for that JID only; leave it out to inherit the global one. Host,
  port and the OMEMO switch are inherited the same way; MUC rooms never are,
  since two JIDs sharing a room should be a deliberate choice.

### Picking the sending account explicitly

Cron jobs and `send_message` have no inbound message to route from. Prefix the
target with `account_jid::` to choose the sender:

```env
XMPP_HOME_CHANNEL=hermes-support@example.org::sam@example.org
```

(`:` can't appear in a JID, so `::` is unambiguous.) An unprefixed target is
resolved in this order: the account that last talked to that peer, the account
that joined that MUC, the account whose `allowed_users` lists the peer, an
account on the same domain as the peer, then the first account. The one-shot
sender only connects the account it needs, not all of them.

## Multiple Hermes profiles

If you want fully separate memory, sessions, and gateway processes, run one
Hermes profile per JID instead:

- `sam-hermes@example.org` for your profile
- `mom-hermes@example.org` for Mom's profile
- `dad-hermes@example.org` for Dad's profile

Each Hermes profile gets its own `.env`, memory, sessions, and gateway process.
Multiple JIDs in one gateway (above) share one Hermes brain; separate profiles
do not.

## Server notes

Prosody needs modules for MUC, HTTP file upload, and the new XEPs. On Debian/Ubuntu:

```bash
sudo apt install prosody
sudo prosodyctl adduser hermes@example.org
```

Enable/configure in Prosody:
- `muc` — group rooms
- `http_file_share` — file upload (XEP-0363)
- `mod_groups` — optional, for ad-hoc command roster

For ejabberd, enable MUC plus `mod_http_upload`. The new features (reactions,
replies, markup) use standard XMPP stanzas and should work on any modern server
supporting XEP-0444, XEP-0461, and XEP-0394.

## Troubleshooting

- `xmpp_auth_failed`: wrong JID/password, or server auth policy issue.
- `xmpp_connect_failed`: DNS/firewall/SRV issue; try `XMPP_HOST`.
- HTTP upload failure: enable XEP-0363 on the server and check max file size.
- DM rejected: add your bare JID to `XMPP_ALLOWED_USERS`.
- MUC silent: add room to `XMPP_MUC_ROOMS` and invite the bot.
- One JID of several never connects: check the gateway log for
  `xmpp: account <jid> failed to connect` — the other accounts keep running.
- Reply came from the wrong JID: the chat had not been seen on any account
  yet, so it fell through to the domain/primary fallback. Use an
  `account_jid::chat_id` target.
- Conversations restarted after adding a second JID: chat ids become qualified
  once more than one account is configured, so Hermes sees them as new chats.

## Features in depth

### Message reactions (XEP-0444)

When Hermes starts processing a request, the adapter sends a 👀 reaction. When it
finishes, ✅ or ❌ is sent depending on success or error. Reactions are visible in
clients that support XEP-0444 (Conversations, Dino, Gajim, etc.).

Reactions can also be sent by Hermes tools; the adapter maps the reaction to the
original message using slixmpp's `xep_0444`.

### Threaded replies (XEP-0461)

When you reply to a bot message, the adapter tracks the thread using XEP-0461
message references. Replies from Hermes are sent back into the same thread so
context is preserved.

### Message markup (XEP-0394)

Markdown-like syntax in Hermes responses is converted to XEP-0394 message markup:
- `**bold**` → `<span style="font-weight: bold">bold</span>
- `` `code` `` → `<code>code</code>
- `` ```block``` `` → `<blockcode>block</blockcode>
  
Clients that support XEP-0394 render this natively. Others get the raw text.

### Data forms (XEP-0004) for clarify

When Hermes needs clarification, the adapter sends an XEP-0004 data form instead
of a plain text list. The form includes:
- A hidden `clarify_id` field
- A list-single choice field with the available options

Users pick one option and submit it. The adapter reads the form response and
forwards it back to Hermes.

### Voice messages (XEP-0447)

Voice messages from Hermes are sent as XEP-0447 Stateless File Sharing (SFS)
messages. The file is uploaded via XEP-0363 HTTP upload first, then a lightweight
SFS reference is sent. This allows clients to preview metadata before downloading.

Voice calls (Jingle) are not yet supported because slixmpp does not include a
Jingle RTP implementation.

### Ad-hoc commands (XEP-0050)

The adapter registers ad-hoc commands on the bot's JID. Users can discover them
with their client's command list (e.g., `/cmd` in Conversations). Currently a
basic command list is exposed; future releases may add Hermes-specific commands.

## Development

The test suite runs standalone — no Hermes checkout required. It uses mocks for the
Hermes gateway and slixmpp internals.

```bash
python -m pytest -q
```

For testing against a real Hermes checkout, set `PYTHONPATH`:

```bash
PYTHONPATH=/path/to/hermes-agent python -m pytest -q
```
