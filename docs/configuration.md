# Configuration reference

Dinnerbell reads its settings from environment variables, which compose loads from `.env`. `dinnerbell init` ([setup.md](setup.md#9-run-dinnerbell)) asks for the values a first install needs, and `.env.example` lists every setting with a comment. An empty value counts as unset.

After you change `.env`, recreate the service:

```sh
podman-compose down && podman-compose up -d
```

With secrets in files, add `-f compose.yaml -f compose.secrets.yaml` to each command, here and below ([Run compose with secret files](setup.md#run-compose-with-secret-files)).

## Settings

These settings are required:

| Setting | Meaning |
|---|---|
| `DINNERBELL_BASE_URL` | The public URL people open, exactly as they type it: the same scheme and host, no explicit `:443`, and no path. It must use `https`, except `http://localhost` or `http://127.0.0.1` for local testing. Any mismatch makes every form fail with "Cross-origin request refused". The sign-in redirect URL is this value plus `/auth/callback`; if your hostname changes, change the redirect URL under **OAuth & Permissions** in the Slack app too, if you use one. |
| `DINNERBELL_SECRET_KEY` | Signs cookies and CSRF tokens. Dinnerbell refuses a key that is shorter than 32 characters, has fewer than 8 distinct characters, or contains placeholder text such as `REPLACE-ME`. Changing it invalidates open forms, sign-in pages, import previews, the assistant's **Review the import** links, unused sign-in codes, and every device's push notifications, but not sessions. A secret. |
| `DINNERBELL_ADMIN_EMAIL` | The first admin. On every start, if no member has this email, Dinnerbell invites it as an admin, so changing it later adds another admin. With Slack for calls and sign-in, while that admin hasn't signed in, Dinnerbell warns at start if nobody in the Slack workspace has the email. If no admin can sign in, see [Get an admin back in](troubleshooting.md#get-an-admin-back-in). |

These settings connect a sign-in provider. Set all three or none. With none, people sign in only with a [code](members.md#sign-in-with-a-code), and [the web app](members.md#the-web-app) is always on:

| Setting | Default | Meaning |
|---|---|---|
| `DINNERBELL_OIDC_ISSUER` | None | The sign-in provider, such as `https://slack.com`. It must publish `/.well-known/openid-configuration`. |
| `DINNERBELL_OIDC_CLIENT_ID` | None | The provider's client ID. |
| `DINNERBELL_OIDC_CLIENT_SECRET` | None | The provider's client secret. A secret. |

These settings connect Slack. The bot connects when both tokens and the channel are set. To run [without Slack](setup.md#set-up-without-slack), leave both tokens and the channel empty:

| Setting | Default | Meaning |
|---|---|---|
| `DINNERBELL_SLACK_TEAM_ID` | None | The workspace ID, such as `T0123ABCD`. Required when the issuer is `https://slack.com`; anyone signing in from another workspace is refused. Leave it empty with other providers. |
| `DINNERBELL_SLACK_BOT_TOKEN` | None | The bot token, starting with `xoxb-`. A secret. |
| `DINNERBELL_SLACK_APP_TOKEN` | None | The Socket Mode app-level token, starting with `xapp-`. A secret. |
| `DINNERBELL_SLACK_CHANNEL` | None | The household channel's ID, such as `C0123ABCD`. Invite the bot to it. |
| `DINNERBELL_SLACK_COMMAND` | `/dinnerbell` | The slash command your Slack app defines. It must match the app's manifest. |

These settings are optional:

| Setting | Default | Meaning |
|---|---|---|
| `DINNERBELL_HOUSEHOLD_NAME` | `Home` | The household name shown in the app. Read on first start only; to change it later, see [Change the name or time zone](#change-the-name-or-time-zone). |
| `DINNERBELL_TIMEZONE` | `America/New_York` | The household time zone, as an IANA name such as `America/Chicago`. It sets when calls go out and when the nightly backup and notification prune run. Set it before first start: `.env.example` holds a placeholder that Dinnerbell refuses, and the default applies only when the variable is unset. Read on first start only; to change it later, see [Change the name or time zone](#change-the-name-or-time-zone). |
| `DINNERBELL_TRUSTED_PROXIES` | None | Comma-separated proxy IP addresses whose `X-Forwarded-For` header Dinnerbell trusts for client addresses. Set one proxy address, never a range, and never an address that other clients share, such as a container gateway. Without it, the rate limiter counts all clients behind a proxy as one: see [The sign-in rate limit](#the-sign-in-rate-limit). |
| `DINNERBELL_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, or `ERROR`. At `DEBUG`, each request logs the peer and client addresses, which shows your proxy's address. |
| `DINNERBELL_SEED_FILE` | None | A catalog file to import on first start, while the catalog is empty. See [Load a catalog on first start](#load-a-catalog-on-first-start). |
| `DINNERBELL_DATABASE_URL` | `sqlite:////data/dinnerbell.db` | The SQLite database. Keep it under `/data`, the container's only writable volume. Backups go to `backups/` next to the database file. |
| `DINNERBELL_OIDC_SCOPES` | `openid email profile` | Scopes requested at sign-in. They must include `openid` and `email`. |
| `DINNERBELL_INSTANCE_LABEL` | None | Marks every page, Slack message, App Home, `/healthz`, and the logs, and allows the test-only commands, such as `TEST` on a [test instance](test-instance.md). Up to 16 letters, digits, spaces, or hyphens. Leave it empty in production. |
| `DINNERBELL_ANTHROPIC_API_KEY` | None | The Anthropic API key for the optional assistant. Without it, the assistant stays off. A secret. See [The assistant](#the-assistant). |
| `DINNERBELL_FEATURES` | None | Comma-separated feature flags to turn on. None exists now. Dinnerbell refuses to start on an unknown name, and ignores the retired `assistant` with a warning; remove it. |

Don't add `DINNERBELL_BUILD` to `.env`: the image sets it on builds from `main`, and even an empty line replaces it. Dinnerbell warns at start about a `DINNERBELL_` variable it doesn't know, most likely a typo, naming the variable but never its value.

To keep the secrets out of `.env`, see [Keep secrets in files](setup.md#keep-secrets-in-files), and for the Anthropic key, [Keep the key in a file](#keep-the-key-in-a-file).

### Change the name or time zone

Dinnerbell reads `DINNERBELL_HOUSEHOLD_NAME` and `DINNERBELL_TIMEZONE` on first start only and keeps them in its database. It ignores a later value, and while one differs, each start logs a warning: the time zone warning names both zones, and the name warning names neither.

To change either after first start, run a command in the running container, then set the variable in `.env` to the same value, so the warning stops:

```sh
podman-compose exec dinnerbell dinnerbell set-timezone America/Chicago
podman-compose exec dinnerbell dinnerbell set-household-name "Elm Street"
```

Each command prints the old and new value, and writes an audit row with no actor. You don't need to restart:

- `set-timezone` takes an IANA time zone name. It refuses while any call is open, including one scheduled for a later day, because the call's times were set in the old zone; let each call it lists finish, or call it off, then run it again. Pages and new Slack messages show times in the new zone at once, calls open in it from the next one, and the running app moves the nightly backup to 03:30, and the nightly notification prune to 04:15, in the new zone within a minute. Nightly copies are one per date, so after a move west the next date may already have its copy, taken in the old zone: the next copy can come up to a day plus the difference between the zones after the last, 40 to 41 hours from `Asia/Tokyo` to `America/Los_Angeles`. For a fresh copy in between, run `dinnerbell backup`, whose copy stays until you delete it.
- `set-household-name` takes up to 80 characters. Quote a name with spaces. Pages show it on their next load.

## The assistant

The optional assistant answers members' questions in plain language and drafts changes for them to confirm; in private, it makes some changes to a member's own stance at once, with **Undo** ([ADR 0009](adr/0009-optional-assistant.md)). It acts only as the member who asks, never with admin rights. It works only when both of these are set:

- `DINNERBELL_ANTHROPIC_API_KEY`. Anthropic bills that key's account for what the assistant uses.
- **Turn on the assistant** on **Admin** > **Assistant**. The tab shows only with the key.

Otherwise, no page, tab, or reply mentions the assistant, and Dinnerbell sends Anthropic nothing.

### Use it on the web

While the assistant is on, each active member has an **Assistant** link in the top bar to their own private conversation; guests get none. See [The Assistant page](members.md#the-assistant-page).

### Talk to it in Slack

Without Slack, skip this section. Members message Dinnerbell directly, or mention @Dinnerbell in the household channel, and Dinnerbell replies in that message's thread. For Slack to deliver those messages, the app needs the assistant manifest, `deploy/slack-app-manifest.assistant.yaml`, which adds a writable **Messages** tab, the `im:history`, `app_mentions:read`, and `reactions:write` scopes, and the `message.im` and `app_mention` events. Apply it before you select **Turn on the assistant**, because App Home tells members they can message Dinnerbell as soon as the switch is on.

1. At [api.slack.com/apps](https://api.slack.com/apps), open the Dinnerbell app and select **App Manifest**.
2. Paste the contents of `deploy/slack-app-manifest.assistant.yaml`, set your hostname in `redirect_urls` again, and select **Save Changes**.
3. Select **Install App** > **Reinstall to Workspace**, and approve the new scopes. The bot token stays the same.

To turn the assistant off for good, paste `deploy/slack-app-manifest.yaml` again and reinstall. Until you do, Slack shows members a **Messages** tab where their messages get no answer.

How it behaves in Slack:

- It reads only text: a direct message with a file gets "I can read only text messages."
- It answers active members only, one message at a time each. A guest, a deactivated member, or someone not linked to a member gets no reply, and their message is neither stored nor sent.
- A direct message thread is private to its member. A channel thread is shared: everyone sees it, and each message acts as the member who wrote it. A draft card in a channel thread shows only to the member who asked.
- While it works, the thread shows "Dinnerbell is thinking…", or, where Slack won't show that status, an :hourglass_flowing_sand: reaction, which is what `reactions:write` is for.
- Replies can't mention anyone or ping the channel, and hold no links: Dinnerbell writes any address in a form Slack doesn't link, such as `hxxps[:]//example[.]com`. The one link it builds itself, from `DINNERBELL_BASE_URL`, is a catalog draft's **Review the import** link to the add-only import preview, which works only for that member, signed in, for 24 hours.

### Choose the model

On **Admin** > **Assistant**, **Model** sets the model that answers members: `claude-sonnet-5-6` (the default), `claude-opus-5-6`, `claude-sonnet-5-5`, `claude-opus-5-5`, or `claude-haiku-5-5`. These are the models Dinnerbell has prices for, which the monthly cap needs. A household keeps the model it has when a release changes the default. A change applies from each member's next message, with no restart, and is audited with the other assistant settings. The Opus models cost twice what the Sonnet models do, so they need a higher cap: at $1, they can't answer any message. The 5.6 models cost the same as the 5.5 ones, but Dinnerbell reserves more for each call, because one more model can answer when Anthropic's safety checks decline a request. Set the cap to at least $2 for `claude-sonnet-5-6`, or for `claude-opus-5-6` $4, or $5 with **Memory** on, so that long conversations with several lookups fit. `claude-opus-5-6` also requires Anthropic to keep requests for 30 days; an Anthropic organization with zero data retention can't use it without Anthropic's approval. **Rollup model**, next to it, is [Memory's](#turn-on-memory).

If you upgrade from a release that read `DINNERBELL_ASSISTANT_MODEL`, the first start keeps the model it names, if Dinnerbell has prices for it. After that, Dinnerbell ignores the variable, and warns at each start until you remove it from `.env`.

### Set the cap

On **Admin** > **Assistant**, set the household's **Monthly cap**, $1 to $100 a calendar month in the household's time zone ($5 by default). Set **Conversation hours**, how long Dinnerbell keeps a conversation after its last message, 0 to 168 (a week; 24 by default). At 0, each message stands alone, and lowering it deletes the conversations already past the new limit at once.

The assistant answers while this month's spending is below the cap. Once spending reaches it, the assistant pauses until the first of next month, or until you raise the cap; nothing else in Dinnerbell stops. A message that starts under the cap can finish over it, by at most one model call's worst case, about $0.65 for a short message with `claude-sonnet-5-6`; real overshoot is usually a few cents. While other members' messages are running and hold the rest of the cap, a new message gets "busy, try again in a minute" instead; once they finish, it either answers or is paused. The page shows what calls have cost, such as "$2.65 of $3.00 used", in total and for each member, and says when the assistant is paused. If the cap is below what even a short message can cost with the household's model, such as $1 with an Opus model, the page says so and names the smallest cap that covers it.

### Turn on Memory

**Turn on Memory** on **Admin** > **Assistant** lets the assistant learn members' tastes from use ([ADR 0012](adr/0012-assistant-memory.md)). It's off by default, and each change is audited with the other assistant settings.

- **What it keeps.** Shortly before a conversation's oldest message reaches **Conversation hours**, and normally within about 5 minutes after a member selects **Clear** on the Assistant page, a rollup reads each member's own messages, in private conversations with the assistant's replies as context, and keeps up to 20 short notes about that member's own tastes and habits, such as "avoids dairy" or "has pizza on Friday nights". A note must quote at least three of the member's own words and use mostly words from that message, so a reply or anyone else's message can't easily supply it. Dinnerbell normalizes the text, and drops a note with hidden or mixed-script characters, a member label, a link, or a word from short lists of instruction words, such as "recommend" or "everyone", and words about others, such as "my wife". A name or nickname, or an instruction in plain taste words, is left to the rollup's prompt, which also says to skip a rating a member gives a meal, and what went wrong with it. Notes about how a meal went expire after 180 days; the rest stay until removed. One pass adds at most 5 notes, and a pass that keeps failing gives up after 3 tries, 10 and 20 minutes apart. Messages written while Memory is off are never rolled up.
- **Notes members ask for.** When a member asks the assistant to remember or save something about their own tastes, it saves the note to that member's record at once, in private conversations and channel threads, through the same checks against that message. It's told to save one only when the member asks, and it never writes to anyone else's record. Such a note is never pushed out to make room, but a later rollup may reword it, and a note about how a meal went still expires after 180 days. A member holds at most 20 notes they edited or asked for; past that, the assistant tells them to remove one first. A message saves at most 3 notes, and each counts toward the 5 things a message does at once. The member removes a saved note on the Assistant page.
- **Who it's shared with.** Every request carries every active member's notes, in private conversations and in channel threads, so the assistant can answer "what would Sam and I both like?" In private, it can also read housemates' **Preferences**: their levels, vetoes, dietary needs, and **I can usually**, which members otherwise can't see. Dietary needs can reveal health or religion. Memory never changes ranking or filters.
- **Rollup model.** The model that writes the notes, `claude-haiku-5-5` by default and recommended. A failed try that may have been billed keeps its whole reservation, about $0.25 with `claude-opus-5-6`, and a pass gives up after 3 failed tries. Each rollup call counts toward the monthly cap under the member whose messages it reads. It waits unless the most it can cost still fits below the cap, so it never pauses members' messages. With Memory on, a message can cost more, since a request can carry up to 16,000 bytes of notes.
- **Controls.** Each member sees, edits, and removes their own notes on the [Assistant page](members.md#what-the-assistant-remembers). **Clear memory** on **Admin** > **Assistant** deletes one member's notes or everyone's, audited. Turning Memory off stops new notes and sends none, and keeps what it has; **Delete all memory** deletes them. Deactivating a member deletes theirs, and `reset-history` and `scrub-test` delete them all. Memory needs **Conversation hours** above 0.

Production and a [test instance](test-instance.md) each keep their own cap and usage in their database. As a backstop, set a monthly spend limit on the key's workspace in the Anthropic Console, and give the test instance its own key, so one limit doesn't stop the other.

### What Dinnerbell sends Anthropic

**Admin** > **Assistant** sums this up and links here; this section is the full list.

- **With every message:** the conversation and what the assistant looks up, with members shown as "Member 1", "Member 2", and so on, plus every active member's display name with their label, such as "Member 2: Theodore", so the assistant can tell who a member means by a name they type. Guests and former members are never listed. Each message also carries the day, date, and time the member sent it, in the household's time zone, such as "Friday, December 11, 2026, at 6:10 PM". A name a member types, or the assistant writes, stays in the conversation as written until Conversation hours delete it, even after that member is deactivated.
- **For questions about what the household ate:** each item's household hint, such as "Well liked", the words every member sees on **Catalog**.
- **When the assistant looks up a call in progress,** as it does when a member asks about the call or votes: every member's answer, as "Member 2" (in, maybe, out, or none yet), the roles each person who's in offered, who joined late, who coordinates, how many guests are in, and how many are eating, as the call shows everyone. Never a guest's name or dietary needs, or the notes, eating times, or away days on an answer.
- **For a call with places nominated to go out to:** each place, who nominated it, as "Member 2", and how many would go out or eat at home, as the call shows everyone. A place a member typed goes as its cuisine only.
- **When the assistant looks up the weather,** while [local weather](#local-weather) is on: the place's name that the postal code found, and the weather Dinnerbell stored, now, today, and tomorrow. Never the postal code, country, or coordinates.
- **For a menu or recipe link a member gives it:** the text of that page, which Dinnerbell fetches. The separate call that drafts items from it carries only the page's text, with no conversation or member data.
- **Only when a member asks about their own data in private,** on the Assistant page or in a direct message: their preferences, vetoes, dietary needs, what they can usually do (cook, pick up, or order), ratings, feedback, and away days. Dietary needs can reveal health or religion.
- **With Memory on, with every message:** every active member's notes, at the start of the member's message, marked as data, up to 16,000 bytes, in private and in channel threads. **In private, when a member asks about a housemate's tastes:** each housemate's levels and vetoes on tags and items, their dietary needs, and **I can usually**, never their ratings, feedback, notes, or away days.
- **With Memory on, for each rollup:** to the rollup model, one member's notes, what their own **Preferences** hold (levels, dietary needs, and **I can usually**), and their own messages from one conversation, in a private conversation with the assistant's replies around them. Never anyone else's messages, a channel thread's replies, the roster, or tools.
- **Never:** emails, Slack IDs, an item's stored notes or links, or anyone else's ratings or notes, and with Memory off, anyone else's preferences or vetoes, except what a member writes in their own message.

Your Anthropic API terms govern how long Anthropic keeps requests; `claude-opus-5-6` requires 30 days. Conversation hours, draft expiry, and **Clear memory** delete only Dinnerbell's live copy: backups keep the conversations, drafts, and memory notes they hold until you delete the backup ([What a backup holds](backup-and-upgrade.md#what-a-backup-holds)).

### Keep the key in a file

`compose.secrets.yaml` doesn't mount the key, because every file it lists must exist and the key is optional. Create `secrets/DINNERBELL_ANTHROPIC_API_KEY`, owned by UID 10001 with mode 600, as [Change a secret file](setup.md#change-a-secret-file) shows for another secret, and add a `compose.override.yaml` next to `compose.yaml`:

```yaml
services:
  dinnerbell:
    secrets:
      - DINNERBELL_ANTHROPIC_API_KEY
secrets:
  DINNERBELL_ANTHROPIC_API_KEY:
    file: ./secrets/DINNERBELL_ANTHROPIC_API_KEY
```

Then remove the key's line from `.env`, and recreate the service. Compose reads the override on its own, unless the other secrets are in files too: then add `-f compose.override.yaml` last to every command that names `compose.secrets.yaml`.

The test instance doesn't read `compose.override.yaml`; see [Secrets in files for test](test-instance.md#secrets-in-files-for-test).

## Web push

While **Admin** > **Web app** is on, Dinnerbell sends push notifications to the devices members turned them on for ([ADR 0010](adr/0010-optional-web-app.md)). It needs no setting of its own, but the host needs outbound HTTPS (port 443) to the push services:

| Host | For |
|---|---|
| `fcm.googleapis.com`, `jmt17.google.com` | Chrome, Edge on Android, and other Chromium browsers |
| `updates.push.services.mozilla.com` | Firefox |
| `*.push.apple.com`, such as `web.push.apple.com` | Safari on iPhone, iPad, and Mac |
| `*.notify.windows.com` | Edge on Windows |

Dinnerbell posts only to these hosts, directly, as [Outbound connections](#outbound-connections) describes, and connects to none of them while the switch is off. A browser whose push service isn't listed gets "That browser's push service isn't one Dinnerbell knows.", and the log line `push subscription refused` names its host. The push key comes from `DINNERBELL_SECRET_KEY`, so changing the secret key ends every device's notifications until each member taps **Turn on notifications** again, or **Turn on** in the banner each page then shows. Apple refuses pushes unless `DINNERBELL_BASE_URL` is `https`, so Dinnerbell warns at start if it isn't.

## Local weather

While **Dinnerbone's weather** on **Admin** > **Web app** is on, Dinnerbell asks Open-Meteo for the weather at the household's postal code ([ADR 0011](adr/0011-local-weather.md), [Dinnerbone's weather](members.md#dinnerbones-weather)). It needs no setting or key of its own, but the host needs outbound HTTPS (port 443) to:

| Host | For |
|---|---|
| `geocoding-api.open-meteo.com` | Finding the place for a postal code, once each time an admin saves it |
| `api.open-meteo.com` | The current weather there, with the next 3 days' forecast in the same request, every 1 to 3 hours |

Dinnerbell calls only these hosts, at addresses it builds itself, directly, as [Outbound connections](#outbound-connections) describes, and connects to neither while local weather is off, the default. If it can't reach them, the den shows the season's weather, and the log says `local weather failed; the den shows the seasonal weather` once, with the reason, until it recovers. Open-Meteo's free API is for non-commercial use: check that its terms fit your install.

## Outbound connections

Except for Slack's API calls and Socket Mode, every request Dinnerbell makes, to the sign-in provider, Anthropic, the push services, menu links, and the weather, ignores proxy and CA bundle environment variables, such as `HTTPS_PROXY` and `SSL_CERT_FILE`, and verifies TLS against Dinnerbell's bundled certificate authorities. None follows a redirect, except a menu link, which follows up to 5, checking that each address is public. The host must reach those services directly. [Allow only the outbound connections Dinnerbell needs](hardening.md#allow-only-the-outbound-connections-dinnerbell-needs) lists the hosts.

If you use Slack, its API calls and Socket Mode still follow these environment variables:

- The first of `HTTPS_PROXY`, `https_proxy`, `HTTP_PROXY`, and `http_proxy` that is set, in that order, is the proxy for every Slack connection, so `HTTP_PROXY` applies to HTTPS too. An empty variable counts as not set. `NO_PROXY` has no effect.
- `SSL_CERT_FILE` and `SSL_CERT_DIR` replace the system's certificate authorities that Slack's connection verifies against.

Set none of them unless the host must reach Slack through a proxy. Whoever can set the container's environment can send Slack's traffic through a proxy of their choosing and, with `SSL_CERT_FILE` or `SSL_CERT_DIR`, make it trust their own certificate, which exposes the Slack tokens.

## The sign-in rate limit

Dinnerbell allows 20 requests a minute to the sign-in pages under `/auth/` from each client address. A sign-in with a provider takes two requests, one with a code three, and a sign-out one. Past the limit, the page says "Too many sign-in attempts. Wait a minute and try again."

Dinnerbell takes a client's address from the connection, or from `X-Forwarded-For` when the connection comes from an address in `DINNERBELL_TRUSTED_PROXIES`. Behind a reverse proxy, every connection comes from the proxy, so without that setting all clients share one count, and one client that hits `/auth/` over and over makes everyone wait up to a minute.

Under rootless podman, leave `DINNERBELL_TRUSTED_PROXIES` empty: every connection to a published port comes from the container network's gateway, such as `10.89.0.1`, so trusting it would let any device that reaches the port directly choose its own count. The exception is a proxy in a container on Dinnerbell's network that connects to Dinnerbell directly, whose address you can trust if you keep it fixed, or update the setting when it changes.

To see what Dinnerbell sees, set `DINNERBELL_LOG_LEVEL=DEBUG` and sign in: each request logs `peer_ip`, the connection's address, and `client_ip`, the address the rate limit counts. Trust the proxy only when nothing but the proxy connects from its `peer_ip`.

## Compose settings

Compose, not Dinnerbell, reads this setting from `.env`:

| Setting | Default | Meaning |
|---|---|---|
| `DINNERBELL_BIND` | `127.0.0.1` | The host address to publish port 8013 on, for production and the test instance. The default works only when your reverse proxy (for Pangolin, Newt) runs on the same host, outside a container network. Otherwise, set the host's address on the interface the proxy reaches, such as `192.168.1.20`. Avoid `0.0.0.0` unless a firewall limits who can reach the port. |

Don't set `DINNERBELL_TAG`, `DINNERBELL_PORT`, or `DINNERBELL_ENV_FILE` in `.env`. The defaults in `compose.yaml` are right for production, and `deploy/dinnerbell-test` refuses to run if `.env` sets them.

These docs are tested with podman-compose 1.0.6 (Ubuntu 24.04's), 1.1.0, 1.5.0, and 1.6.0, and Docker Compose 2.40.

## Load a catalog on first start

To have Dinnerbell import a catalog file the first time it starts, do this before that first start:

1. Write the file as `seed/my-catalog.yaml`, in the [catalog format](catalog-format.md). A bundle has no `seed/` directory, so create it. In a clone, start from the example; git ignores the rest of `seed/`.

   ```sh
   cp seed/example.yaml seed/my-catalog.yaml
   ```

2. Create `compose.override.yaml` next to `compose.yaml` to mount the file read-only. Compose reads it automatically unless you pass `-f`; with secrets in files, add `-f compose.override.yaml` last.

   ```yaml
   services:
     dinnerbell:
       volumes:
         - ./seed/my-catalog.yaml:/seed/catalog.yaml:ro
   ```

3. In `.env`, add this line:

   ```sh
   DINNERBELL_SEED_FILE=/seed/catalog.yaml
   ```

On first start, only the admin is a member, so the import skips every other cook. After you invite everyone, import the same file again on the **Catalog** page to fill in the cooks. Do that before you edit those items in the app, because the file's fields replace what's stored.

## Resource and log limits

`compose.yaml` caps the container, and the test instance, so a runaway process or a noisy log can't take the host.

| Key | Value | Why |
|---|---|---|
| `pids_limit` | `256` | Measured: 6 processes and threads at idle, 47 after 300 concurrent requests. |
| `mem_limit` | `512m` | Measured: about 100 MiB at idle, 130 MiB peak after 300 concurrent requests. The rest leaves room for badge rendering and large catalog imports. |
| `logging` | `json-file`, `max-size: 10m`, `max-file: "3"` | At most 30 MB of logs. |

If `podman inspect` shows the container `OOMKilled`, raise `mem_limit` in a `compose.override.yaml`.

Docker Compose and podman-compose 1.6.0 apply all three keys. podman-compose 1.0.6 ignores `pids_limit` without a warning, so upgrade it to get the process cap, and older podman releases ignore `max-file`.
