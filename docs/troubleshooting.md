# Troubleshoot Dinnerbell

Find your symptom in the table. Rows about Slack, its app, or its tokens apply only if you use Slack. A startup error names the setting and how to fix it: [configuration.md](configuration.md) has each setting's rules, and [Keep secrets in files](setup.md#keep-secrets-in-files) covers secret file errors. For the test instance, see [Troubleshoot the test instance](test-instance.md#troubleshoot-the-test-instance).

After you fix a setting, recreate the service: `podman-compose down && podman-compose up -d`, or `docker compose` with Docker. With secrets in files, add `-f compose.yaml -f compose.secrets.yaml` to each `podman-compose` command on this page ([Run compose with secret files](setup.md#run-compose-with-secret-files)).

## Common problems

| Symptom | Cause | Fix |
|---|---|---|
| Slack says "redirect_uri did not match" after **Sign in** | The app's redirect URL isn't exactly `https://<host>/auth/callback`. | Fix it under **OAuth & Permissions** > **Redirect URLs**, and check `DINNERBELL_BASE_URL`. |
| Sign-in says "Too many sign-in attempts" | More than 20 requests to the sign-in pages in a minute, counting every client behind your proxy together unless `DINNERBELL_TRUSTED_PROXIES` is set. | Wait a minute and sign in again. See [The sign-in rate limit](configuration.md#the-sign-in-rate-limit). |
| Sign-in returns to a Pangolin login page or loops | Pangolin authentication is on. | Turn off **Use Platform SSO**, and leave password, PIN, email OTP, and header auth off. |
| Every form fails with "Cross-origin request refused", or sign-in loops to the start page | `DINNERBELL_BASE_URL` differs from the URL in the browser: another host, a LAN IP, an explicit `:443`, or `http://`. | Set it to exactly the URL people type. Open Dinnerbell only at that URL. |
| Sign-in says "This household hasn't invited you yet" or "Your email address isn't verified" | The email on the person's Slack or other provider account differs from the invited one, or isn't verified. | Compare the emails on **Admin** > **Members** and in that account, and fix the member's email. If no admin can sign in, see [Get an admin back in](#get-an-admin-back-in). |
| "That code didn't work" | The code is mistyped, used, older than 15 minutes, or replaced by a newer one. Changing `DINNERBELL_SECRET_KEY` also ends unused codes. | Get a new one: from **Preferences** > **Devices** where you're signed in, from an admin, or, for an admin, [from the host](#get-an-admin-back-in). |
| Sign-in says "That email is already linked" | The member signed in with another account before, such as with your previous provider. | Use that account. If you changed providers, [clear the links](setup.md#switch-providers-on-an-existing-install). |
| The first admin signs in, but lands on a guest's page with no **Admin** | `DINNERBELL_ADMIN_EMAIL` didn't match their Slack email, so they joined from the channel as a guest. | Fix `DINNERBELL_ADMIN_EMAIL` and recreate the service. Their next **Sign in with Slack** makes them the admin. Then deactivate the mistyped admin on **Admin** > **Members**. |
| The log says `Nobody in the Slack workspace has the email in DINNERBELL_ADMIN_EMAIL` | The first admin's email is mistyped, or isn't the one on their Slack account. | Fix `DINNERBELL_ADMIN_EMAIL` and recreate the service, or [add an admin](#get-an-admin-back-in). |
| Sign-in says "Wrong workspace" | They signed in to another Slack workspace. | Ask them to sign in to your household workspace. |
| A member taps a button and Slack says "I don't know your Slack account yet" | Their Slack account isn't linked, often because the emails differ. | Ask them to sign in to the web app once, or link them on **Admin** > **Members**. |
| Startup error `The sign-in provider is only partly set` | One or two of `DINNERBELL_OIDC_ISSUER`, `DINNERBELL_OIDC_CLIENT_ID`, and `DINNERBELL_OIDC_CLIENT_SECRET` are empty. `.env.example` sets the issuer to Slack's. | Set all three. To sign in with codes only, empty all three. |
| Startup error about a token prefix | The tokens are swapped. | The app token starts with `xapp-`, and the bot token with `xoxb-`. |
| Calls go out at the wrong hour, or the log warns `DINNERBELL_TIMEZONE is ..., but the household's time zone is ...` | The household's time zone, set on first start, isn't yours. Changing `DINNERBELL_TIMEZONE` later does nothing. | Run `dinnerbell set-timezone` with your zone, then set `DINNERBELL_TIMEZONE` to match. See [Change the name or time zone](configuration.md#change-the-name-or-time-zone). |
| The log warns `ignoring environment variables that match no setting` | A `DINNERBELL_` name in `.env` is misspelled, so that setting keeps its default. | Fix the name (see [configuration.md](configuration.md)). |
| `migrate` or `serve` says `Can't back up the database before migrating it` | The backup before a migration failed, often because the disk is full. Nothing changed, and the container restarts until the backup succeeds. | Free space on the volume, or fix the `backups` directory's permissions. See [Upgrade](backup-and-upgrade.md#upgrade). |
| `migrate` or `serve` says `Can't open or write the database`, or `Can't read the database` | The disk is full, or the user Dinnerbell runs as (UID 10001 in the image) doesn't own the data folder, as after `podman volume import`. Less often, the database file is damaged. The message has the folder and its free space. | Free space first. If the disk isn't full, stop Dinnerbell, and [give the volume back to the container's user](#give-the-data-volume-back-to-the-containers-user). Only if neither helps, restore the newest backup: follow [Roll back](backup-and-upgrade.md#roll-back), but skip step 2, and in step 3 pick the newest file, usually last night's `dinnerbell-YYYY-MM-DD.db`. |
| `/healthz` reports `"disk":"low"` | The data volume has less than 100 MB free. On a full disk, Dinnerbell can't save anything. | Free space on the host. **Admin** > **Health** shows how much is left. |
| `/healthz` reports `"slack":"error"`, and the log says `Slack is only partly set` | Some of `DINNERBELL_SLACK_BOT_TOKEN`, `DINNERBELL_SLACK_APP_TOKEN`, and `DINNERBELL_SLACK_CHANNEL` are set, but not all. Dinnerbell runs, but posts nothing to Slack, and those messages are lost. | Set the ones the log names. If you don't use Slack, leave all three empty. |
| `migrate` or `serve` says `The database is locked` | Another process, such as `reset-history`, held the write lock. Nothing changed. | Wait for it to finish, and try again. |
| After an upgrade or restart, Dinnerbell restarts in a loop, and the log says `DINNERBELL_SECRET_KEY is required but not set` | You keep secrets in files, but ran compose without `compose.secrets.yaml`. | Recreate the service with `-f compose.yaml -f compose.secrets.yaml`, then `-f compose.override.yaml` if you have one ([Run compose with secret files](setup.md#run-compose-with-secret-files)). |
| Production starts with an empty database | You ran compose from another directory, with another project name, or as another user, so it created a new volume. | Run `podman-compose down`, and start it again as before. Your data is still in the old volume. |
| `/healthz` reports `"slack":"not_configured"` | None of `DINNERBELL_SLACK_BOT_TOKEN`, `DINNERBELL_SLACK_APP_TOKEN`, and `DINNERBELL_SLACK_CHANNEL` is set. | If you use Slack, set all three. If you don't, this is expected. |
| `/healthz` reports `"slack":"disconnected"` for more than a minute | The host can't reach Slack. | Allow outbound HTTPS and WebSocket connections to Slack's [hosts](hardening.md#allow-only-the-outbound-connections-dinnerbell-needs). |
| Someone never hears about calls, and nothing failed | They get only pushes, but haven't turned on notifications on any device. **Today** tells them so. | Have them [turn on notifications](members.md#turn-notifications-on-or-off). On an iPhone, that works only in the app on the Home Screen. |
| Pushes never arrive, and the log says `push failed, will retry` with `ConnectError` or `ConnectTimeout` | The host can't reach the push services. | Allow outbound HTTPS to the hosts in [Web push](configuration.md#web-push). |
| With local weather on, the den shows the season's weather, **Admin** > **Web app** says "Couldn't reach the weather service since", and the log says `local weather failed; the den shows the seasonal weather` | The host can't reach Open-Meteo, or got an answer it couldn't use. The line's `reason` says which, such as `timeout`, `network`, or `status`. | Allow outbound HTTPS to the hosts in [Local weather](configuration.md#local-weather). Dinnerbell tries again every 1 to 3 hours, and logs `local weather recovered` when it gets through. |
| **Admin** > **Web app** says push services are refusing notifications, and the log says `push services are refusing Dinnerbell's signature` | The server's clock is off by more than a few minutes, or `DINNERBELL_SECRET_KEY` changed. | Fix the clock (NTP). After a key change, members tap **Turn on notifications** again, or **Turn on** in the banner. |
| The log says `Slack refused DINNERBELL_SLACK_BOT_TOKEN` | The bot token is wrong, revoked, or from another app. Notifications wait until it's fixed. | Copy the **Bot User OAuth Token** from **Install App** again. |
| The log says `Slack refused DINNERBELL_SLACK_APP_TOKEN` | The app-level token is wrong or lacks `connections:write`, or Socket Mode is off. | Create the token again ([section 3](setup.md#3-create-the-app-level-token)), and check that **Socket Mode** is on. |
| The log says `The bot token belongs to Slack workspace T…, but DINNERBELL_SLACK_TEAM_ID is T…` | The app is installed in another workspace. | Install it in your household workspace, or correct the team ID. |
| The log says `Slack can't find the channel` | `DINNERBELL_SLACK_CHANNEL` isn't a channel ID, or the channel is private and the app lacks `groups:read`. | Copy the ID that starts with `C` ([section 6](setup.md#6-find-the-team-id-and-channel-id)), and use a public channel. |
| The log says `The bot isn't a member of the channel` | The bot isn't invited. | Send `/invite @Dinnerbell` in the channel. Dinnerbell notices within a minute. |
| The log says `The channel … is archived` | The channel is archived. | Unarchive it, or set `DINNERBELL_SLACK_CHANNEL` to another channel. |
| A notification didn't arrive, or `/healthz` shows `outbox.failed` above 0 | Slack refused it for good, such as a direct message to someone with no Slack link, or a push service refused a web push. | **Admin** > **Health** lists the newest failed notifications with who each was for and why; only the tab shows the reason, as the log's `notification delivery gave up` line has only IDs. Fix the link or the channel. |
| You don't know whether last night's backup ran | The host was off or asleep at 03:30, the disk is full, or nothing's wrong. | **Admin** > **Health** shows the newest backup's time and file, and warns when it failed or is more than 36 hours old. See [Back up](backup-and-upgrade.md#back-up). |
| You want to know who changed something, such as the schedule | Every admin action and schedule change writes an audit row. | **Admin** > **Health** lists the 50 newest audit rows: when, who, what, and to what. For older rows, query the `audit` table in a [backup copy](backup-and-upgrade.md#back-up). |
| `/healthz` reports the scheduler `stale` or `stopped` after the host's clock was set back, such as by an NTP correction | The scheduler's jobs wait for the clock to reach each one's next due time, so the heartbeat, calls, and notifications stop for as long as the clock went back. | Restart the container: `podman-compose restart dinnerbell`. Calls catch up on the next tick. |
| `/healthz` shows `stuck_calls` above 0 | A call's next step, such as closing its answers, has failed for more than an hour. A restart doesn't help. | A banner on **Admin** lists each stuck call. Call it off, or re-run a voting or decided call from its **Admin** menu. Report the `could not advance call` log line on the issue tracker. |
| Badges show as text, and the log says `badge art not available` with `missing_scope` | The Slack app lacks `files:write`. | Paste the current manifest and reinstall the app (see [Upgrade](backup-and-upgrade.md#upgrade)). |
| Badges show as text, and the log says `slack refused badge art` | Slack refused the art. | Check that the host can reach `files.slack.com`. If it can, report the line, with its `slack_error`, on the issue tracker. |
| Members message or mention Dinnerbell and get no reply | The assistant is off, or the Slack app still has the default manifest, which doesn't deliver those messages. | Check both conditions in [The assistant](configuration.md#the-assistant), and apply the assistant manifest ([Talk to it in Slack](configuration.md#talk-to-it-in-slack)). |
| On the **Assistant** page, a reply appears all at once when it's done, instead of as it's written | A proxy between the browser and Dinnerbell buffers or compresses the reply's stream. | See [Let the Assistant's replies stream](#let-the-assistants-replies-stream). |

## Give the data volume back to the container's user

The volume's top folder and everything in it must belong to UID 10001. With rootless podman and Dinnerbell stopped, check the owner, and fix it. For the test instance, use `dinnerbell-test_dinnerbell-data`.

```sh
data="$(podman volume inspect dinnerbell_dinnerbell-data --format '{{.Mountpoint}}')"
podman unshare ls -lan "$data"
podman unshare chown 10001:10001 "$data"
```

In the listing, the line for `.` is the top folder. If the files don't belong to 10001 either, run the `chown` again with `-R`. Under rootful podman or Docker, run the same commands as root, without `podman unshare`. Then start Dinnerbell.

## Let the Assistant's replies stream

On the **Assistant** page, a reply shows while the model writes it: the page reads the response to its message as it arrives (`Content-Type: text/event-stream`). It updates up to 20 times a second, a few characters or words at a time, from the first. Every proxy on the way must pass each piece on as it comes, without buffering or compressing the response. If one doesn't, the reply still arrives, all at once when it's done, as before. If it arrives in bursts of many words, a proxy is holding pieces back; check the same settings.

- **Pangolin or Traefik:** Traefik flushes an event stream as it comes, with no setting. Don't attach a `compress` middleware to Dinnerbell's router, or add `text/event-stream` to its `excludedContentTypes`.
- **Cloudflare Tunnel:** `cloudflared` and Cloudflare pass an event stream on as it comes. If you set **Response Body Buffering** in a configuration rule, leave it at **None** for Dinnerbell's hostname.
- **nginx:** Dinnerbell sends `X-Accel-Buffering: no`, which turns off nginx's buffering for the reply. Don't add `gzip` for `text/event-stream`.
- **Any other proxy:** turn off response buffering and compression for `text/event-stream`, and allow at least 20 seconds between bytes: Dinnerbell sends a keep-alive line every 15 seconds while the model thinks.

To check, open the Assistant page on your proxy's hostname and ask for something long, such as "Suggest five dinners and say why." The reply should grow in pieces before the draft cards show.

## Get an admin back in

An active admin who can't sign in can get a [code](members.md#sign-in-with-a-code) from the host while the web app is on, which it always is without a sign-in provider. The command prints the code, which works once, for 15 minutes, and writes an audit row without it. A new code replaces their last one.

```sh
podman-compose exec dinnerbell dinnerbell admin code you@example.com
```

If the command says that the web app is off, or that no active admin has that email, such as after a mistyped `DINNERBELL_ADMIN_EMAIL` or when the only admin lost their Slack account, make an admin from the host. Anyone with a shell on the host already owns the database, so this command adds no risk.

```sh
podman-compose exec dinnerbell dinnerbell admin add you@example.com
```

Use the email on the person's Slack account, or on their account with your provider. Without a provider, any email works. The command does the following, prints what it did by member ID, and writes an audit row:

- If no member has that email, it invites one as an admin. Otherwise it makes that member an admin, and reactivates them if they were deactivated.
- It clears the member's sign-in and Slack links, and signs them out everywhere, so their next sign-in with that email claims the admin, from a new account too.
- A guest is never made the admin. If someone joined from the channel as a guest with that Slack email and signed in on the web, their next **Sign in with Slack** folds the guest into the admin. If that guest uses a Slack guest account or was removed, the command clears the guest's sign-in link instead. If the guest still holds their Slack account, the command says so: once you're in, clear its Slack link on its guest row, then set your Slack member ID on your row.

Then sign in. With no sign-in provider, run `dinnerbell admin code` with that email first. If `DINNERBELL_ADMIN_EMAIL` was mistyped, fix it too, and deactivate the mistyped admin on **Admin** > **Members**: until you do, anyone whose Slack or provider account has that email can sign in as an admin.

## Check /healthz

`https://<your hostname>/healthz` reports Dinnerbell's state as JSON:

| Key | Meaning |
|---|---|
| `status` | `ok`; `degraded`, with HTTP 200, when something below needs attention; or `error`, with HTTP 503, when the database is unreachable or the scheduler hasn't ticked for 5 minutes. |
| `version` | The running version, also shown in the page footer. |
| `database` | `ok` or `unreachable`. |
| `scheduler` | Its `status` and `last_tick`. A tick older than 90 seconds reports `degraded`. |
| `slack` | `connected`; `disconnected`, Dinnerbell can't reach Slack and is retrying; `error`, a startup check failed, or only some of the Slack settings are set, and the log says how to fix it; or `not_configured`, no Slack setting is set, which is normal without Slack. `disconnected` and `error` report `degraded`. |
| `outbox` | `backlog`: notifications waiting, such as while Slack is down. `failed`: notifications that gave up; the count falls as Dinnerbell deletes old ones, about 90 days later ([What Dinnerbell deletes](backup-and-upgrade.md#what-dinnerbell-deletes)). `oldest_pending_age`: seconds the oldest has waited; over an hour reports `degraded`, and after 24 hours it's dropped, not sent late. `null` while the database is unreachable. |
| `push` | Only while the web app is on. `backlog`: pushes waiting. `oldest_pending_age`, `null` when none waits: over an hour reports `degraded`, and after 24 hours a push closes unsent. |
| `backup` | `last_success`, and `failing`, which reports `degraded`. |
| `stuck_calls` | Calls whose next step has been due for more than an hour. Above 0, or `null` when the check failed or is out of date, reports `degraded`. |
| `disk` | `ok`; `low`, the data volume has less than 100 MB free, which reports `degraded`; or `unknown`, the system doesn't say. |
| `instance`, `slack_dms_dropped` | On a test instance only: its label, and the direct messages withheld from people outside the test channel. |

**Admin** > **Health** shows the same report in words, with the newest backup's file, the failed notifications, and the audit log. To be alerted on `degraded`, see [Monitor it](hardening.md#monitor-it).

## Read the logs

Dinnerbell writes one JSON line per entry to standard output, including one for every action on a call and every refusal. Logs never contain emails, tokens, sign-in subjects, calendar URLs, or what members write.

| Field | What it holds |
|---|---|
| `msg` | What happened: an action such as `answer`, `propose`, `vote`, or `call_off`; a scheduler step such as `opened`, `voting`, or `decided`; `refused`; or a delivery, such as `notification delivered` or `notification delivery gave up`. |
| `event_id`, `run`, `slot`, `day` | The call or offer. `run` goes up each time a call starts again. |
| `state_before`, `state_after` | The call's state before and after. A refusal has `state` instead. |
| `member_id`, `member` | Who acted. Scheduler lines have neither. |
| `item_id`, `item`, `mode` | The place, such as the pick proposed, voted for, or decided. |
| `channel` | Where the action came from: `slack`, `web`, `cli`, or `scheduler`. |
| `request_id` | One tap, request, or scheduler run. The web returns it in the `X-Request-ID` header. |
| `reason`, `refusal` | On a refusal: a short code, such as `not_in`, `responses_closed`, `cook_list`, or `stale_run`, and the message the member saw. |
| `kind`, `channel_id`, `message_ts` | On a delivery: the notification, and where Slack posted it. |
| `end_reason` | Why a call ended on its own: `too_few`, `no_coverage`, or `missed`. |

To follow call 12, filter on its ID, or use `jq`. To see everything one tap did, filter on its `request_id`.

```sh
podman-compose logs dinnerbell 2>&1 | grep '"event_id": 12,'
podman-compose logs dinnerbell 2>&1 | grep -o '{.*}' \
  | jq -c 'select(.event_id == 12) | {ts, msg, member, item, state_after, reason, refusal}'
```

