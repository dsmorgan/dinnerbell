# Run a test instance

A test instance is an optional second Dinnerbell on the same host, with its own database, secrets, and hostname, and, if you use Slack, its own Slack app and channel. Use it to run builds from `main`, and to rehearse each release on a copy of your data before your household sees it ([ADR 0006](adr/0006-test-instance.md)).

Setup takes about half an hour, after a working production install ([setup.md](setup.md)). Stop test when you aren't using it. The commands use podman; for Docker, see [Docker](#docker).

## One clone, two instances

Both instances run from your production clone or bundle, as the same user:

| | Production | Test |
|---|---|---|
| Command | `podman-compose ...` | `deploy/dinnerbell-test ...` |
| Env file | `.env` | `.env.test` |
| Secret files (optional) | `secrets/`, with `-f compose.yaml -f compose.secrets.yaml` on [every command](setup.md#run-compose-with-secret-files) | `secrets-test/`, used when the files are there |
| Image tag | The release in `compose.yaml` | `main` in a clone, the bundle's release in a bundle, or the release you're rehearsing |
| Data volume | `dinnerbell_dinnerbell-data` | `dinnerbell-test_dinnerbell-data` |
| Host port | 8013 | 8014 |
| Slack app and command, with Slack | Dinnerbell, `/dinnerbell` | Dinnerbell Test, `/dinnerbell-test` |
| Pangolin authentication | Off | On |

The instances share `compose.yaml`, `DINNERBELL_BIND`, and, with Slack, the workspace. Test doesn't read `compose.override.yaml`. The secret key must differ, and so must any Slack tokens and client secret. Either instance can run without Slack, whatever the other does.

## Create the test channel and Slack app

To run test without Slack, skip this section. Otherwise, use the same workspace as production.

1. Create a channel named `#dinnerbell-test-channel`, which can be private, and invite only the people who test with you. Test mentions and messages only members of this channel.
2. Create a second Slack app as in [section 2 of setup.md](setup.md#2-create-the-slack-app), but paste `deploy/slack-app-manifest.test.yaml`, and replace `dinnerbell-test.example.com` with your test hostname. For its icon, upload [`deploy/slack-app-icon-test-1024.png`](../deploy/slack-app-icon-test-1024.png).
3. Create its app-level token, install it, and copy its bot token, client ID, and client secret, as in sections 3 to 5.
4. Copy the test channel's ID, as in section 6.
5. In `#dinnerbell-test-channel`, invite the bot: `/invite @Dinnerbell Test`.

Never reuse production's tokens: Socket Mode delivers each event to one connection, so two instances on one app split button taps between them.

To try the assistant on test, paste `deploy/slack-app-manifest.assistant.test.yaml` instead, now or later ([Talk to it in Slack](configuration.md#talk-to-it-in-slack)), and give test its own Anthropic key ([Set the cap](configuration.md#set-the-cap)).

## Write .env.test

`dinnerbell init --test` writes `.env.test` from your answers: the test hostname, whether test uses Slack, and, with Slack, the team ID and the test app's values. It generates a new secret key, sets the `TEST` label and, with Slack, the `/dinnerbell-test` command, and refuses production's secrets, client ID, and URL from the `.env` next to it. From your install's directory, replacing `X.Y.Z` with the release production runs, run:

```sh
podman run --rm -it --userns keep-id --user "$(id -u):$(id -g)" -v "$PWD:/out:z" \
  ghcr.io/dsmorgan/dinnerbell:X.Y.Z init --test --output /out/.env.test
```

To write it by hand instead, copy `.env.test.example` to `.env.test`, run `chmod 600 .env.test`, and fill it in. Without Slack, empty its Slack and sign-in values, as the file's first comment says. Never commit it.

### Secrets in files for test

To keep test's secrets in files, follow [Keep secrets in files](setup.md#keep-secrets-in-files) in `secrets-test/`, from `.env.test`, and check them with `deploy/check-secrets --env-file .env.test secrets-test`. Test needs no `-f` options: when any of the four files exists, `deploy/dinnerbell-test` mounts them and requires all four.

Test's [Anthropic API key](configuration.md#the-assistant) can live in `secrets-test/DINNERBELL_ANTHROPIC_API_KEY`, with or without the four. When the file exists, `deploy/dinnerbell-test` mounts it; test never reads production's key file or needs a `compose.override.yaml` for it.

1. Write the key into the file, owner-only and with no trailing newline. To keep it out of your shell history, run `unset HISTFILE` first, or start the command with a space if your shell ignores such lines (`HISTCONTROL=ignorespace` in bash, `setopt HIST_IGNORE_SPACE` in zsh).

   ```sh
   ( umask 077 && mkdir -p secrets-test && printf '%s' '<test key>' >secrets-test/DINNERBELL_ANTHROPIC_API_KEY )
   ```

2. Give the file to the container's user, UID 10001, with mode 600. With rootful Docker, use `sudo chown 10001:10001` instead of `podman unshare chown`.

   ```sh
   chmod 600 secrets-test/DINNERBELL_ANTHROPIC_API_KEY
   podman unshare chown 10001:10001 secrets-test/DINNERBELL_ANTHROPIC_API_KEY
   ```

3. Delete the `DINNERBELL_ANTHROPIC_API_KEY` line from `.env.test`, or leave it empty. If the line and the file both hold a value, they must match, or test refuses to start.
4. Recreate test with `deploy/dinnerbell-test down` and `deploy/dinnerbell-test up -d`. Its first line includes `Anthropic key from secrets-test/DINNERBELL_ANTHROPIC_API_KEY`, and the log no longer warns that `DINNERBELL_ANTHROPIC_API_KEY is set in the environment`.

To go back to `.env.test`, put the line back, and delete the file.

## Add the Pangolin resource

1. Create a public HTTP resource for the test hostname, with the target on the host's port 8014.
2. Leave **Use Platform SSO** on, and allow only your own Pangolin user.

Test runs unreleased code, so it stays behind Pangolin's login. Sign in to Pangolin first, then to Dinnerbell. If Slack's redirect lands on a Pangolin login page, do both again.

Pangolin protects only the hostname, so use your host firewall to allow port 8014 only from the address Newt connects from. With rootful Docker, published ports skip `ufw` rules, so add the rule to the `DOCKER-USER` chain.

## Start, stop, and refresh

`deploy/dinnerbell-test` runs `podman-compose` for test, and takes any compose command:

```sh
deploy/dinnerbell-test pull
deploy/dinnerbell-test up -d
deploy/dinnerbell-test logs dinnerbell
deploy/dinnerbell-test down
```

- To pick up a newer `main`, run `pull`, then `down` and `up -d`. The `main` tag moves with every merge and isn't attested, so give test no production data except a scrubbed copy.
- To check test, look for the TEST banner, or `"instance":"TEST"` from `curl -s http://<DINNERBELL_BIND>:8014/healthz`. Test is usually stopped, so don't give it an always-on monitor.
- A new test instance starts with an empty database and invites `DINNERBELL_ADMIN_EMAIL`. Without Slack, get that admin's sign-in code with `deploy/dinnerbell-test exec dinnerbell dinnerbell admin code you@example.com`. Add test members on **Admin** > **Members**, or [copy production's data](#copy-production-data-into-test).

Always run test through `deploy/dinnerbell-test`, never `podman-compose` directly: running compose yourself can put test's settings on production's database. The script sets the project, volume, env file, tag, and port together, and refuses anything that would mix test and production, naming the reason. `deploy/dinnerbell-test --help` lists every check and variable.

To change what the script uses, set a variable in front of a command, such as `DINNERBELL_TAG=X.Y.Z deploy/dinnerbell-test up -d`. Never `export` these variables: production's compose commands in the same shell would read them too.

### Start test at boot

To start test at boot with podman, install `deploy/dinnerbell-test.service` as in [Start at boot](setup.md#start-at-boot), with `dinnerbell-test` in place of `dinnerbell`. It starts test on the script's default tag, so a reboot ends a rehearsal on another tag.

## Copy production data into test

A copy of production's data tests migrations and features against real history. It holds member emails, so keep it on the host, and scrub it before test starts.

1. Stop test. If it has never run, start and stop it once so its volume exists.

   ```sh
   deploy/dinnerbell-test down
   ```

2. Check that both volumes exist. If production's has another name, use that name below.

   ```sh
   podman volume exists dinnerbell_dinnerbell-data && podman volume exists dinnerbell-test_dinnerbell-data && echo ok
   ```

3. List production's backups, and pick the newest nightly `dinnerbell-YYYY-MM-DD.db` or a `pre-upgrade-*.db`. That backup is the original, so `scrub-test` takes no backup of its own. Replace `X.Y.Z` with the release production runs.

   ```sh
   podman run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
     --entrypoint ls -v dinnerbell_dinnerbell-data:/prod:ro \
     ghcr.io/dsmorgan/dinnerbell:X.Y.Z /prod/backups
   ```

4. Copy it over test's database, replacing the file name. Production's volume is mounted read-only.

   ```sh
   podman run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
     --entrypoint sh \
     -v dinnerbell_dinnerbell-data:/prod:ro \
     -v dinnerbell-test_dinnerbell-data:/data \
     ghcr.io/dsmorgan/dinnerbell:X.Y.Z \
     -c 'umask 077 && rm -f /data/dinnerbell.db-wal /data/dinnerbell.db-shm && cp /prod/backups/dinnerbell-YYYY-MM-DD.db /data/dinnerbell.db'
   ```

5. Scrub the copy, with test still stopped. Keep at least one active admin, usually yourself, and repeat `--keep` for each person who tests with you.

   ```sh
   deploy/dinnerbell-test run --rm dinnerbell scrub-test --keep you@example.com
   ```

   Before it changes anything, `scrub-test` prints the household, its last activity, and counts of members, slots, open events, unsent notifications, and feedback. Check that they match the backup, and that the last activity is close to the backup's date, then type `scrub`, or, without a terminal, run the command again with `--yes`.

6. Start test.

   ```sh
   deploy/dinnerbell-test up -d
   ```

`scrub-test` runs only while `DINNERBELL_INSTANCE_LABEL` is set. It:

- Deactivates, signs out, and unlinks from Slack every member you didn't keep, and redacts the audit rows that name their Slack accounts.
- Strips guests of their names, emails, Slack links, and dietary needs.
- Deletes every refused sign-in from the audit log, since each holds a stranger's email.
- Turns off every slot, ends open calls silently, and empties the outbox.
- Marks unannounced badges and the last monthly recap as done.
- Deletes all feedback on meals and the places calls have shown.
- Turns the assistant off and deletes its conversations, drafts, and memory notes.
- Deletes every web push device, so turn on notifications on test again for each device you test with.
- Deletes Dinnerbone's local weather setting with its postal code and place. To try local weather on test, turn it on again on **Admin** > **Web app** with a code of your choosing.

It keeps the meal log, catalog, and preferences. It migrates the database first, so run it with the tag you start next: an older release refuses a database that a newer one migrated.

The copy keeps production's household name and time zone, whatever `.env.test` says, so test warns on each start until you set `DINNERBELL_HOUSEHOLD_NAME` and `DINNERBELL_TIMEZONE` in `.env.test` to production's values.

To rehearse a call after a scrub, start one on **Today** or with `/dinnerbell-test call`, or turn a slot on on the **Schedule** page.

## Reset test to an empty database

To try a first install, such as one without Slack, start test on an empty database, and put its data back afterward. This deletes test's data only. Production's volume, `dinnerbell_dinnerbell-data`, has nearly the same name, so check each `podman volume` command before you run it. These commands need podman; `docker volume` has no export or import.

1. Stop test, and export its volume. The export holds member emails, so the commands keep it owner-only, in `secrets-test/aside/`, which git ignores.

   ```sh
   deploy/dinnerbell-test down
   ( umask 077 && mkdir -p secrets-test && mkdir secrets-test/aside &&
     podman volume export dinnerbell-test_dinnerbell-data -o secrets-test/aside/data.tar )
   ls -l secrets-test/aside/data.tar
   ```

   Go on only if the commands printed no error, and the file is there and isn't empty. If `mkdir` says `File exists`, an earlier reset's data is still there: go back first. To start empty again without going back, stop test, delete `.env.test` and any new secret files, and continue from step 3.

2. Move `.env.test`, and any of the four secret files, aside. The Anthropic key's file stays.

   ```sh
   mv .env.test secrets-test/aside/
   for name in SECRET_KEY OIDC_CLIENT_SECRET SLACK_BOT_TOKEN SLACK_APP_TOKEN; do
       file="DINNERBELL_$name"
       [ ! -e "secrets-test/$file" ] || mv "secrets-test/$file" secrets-test/aside/
   done
   ```

3. Delete test's volume.

   ```sh
   podman volume rm dinnerbell-test_dinnerbell-data
   ```

4. [Write a new `.env.test`](#write-envtest) with `init --test`, and start test with `deploy/dinnerbell-test up -d`.

To go back:

1. Stop test, and replace its volume with the export.

   ```sh
   deploy/dinnerbell-test down
   podman volume rm dinnerbell-test_dinnerbell-data &&
   podman volume create dinnerbell-test_dinnerbell-data &&
   podman volume import dinnerbell-test_dinnerbell-data secrets-test/aside/data.tar
   ```

2. Give the volume to the container's user. After the import, its top folder belongs to root, and without this step Dinnerbell stops with `Can't read the database at /data/dinnerbell.db (OperationalError)`.

   ```sh
   podman unshare chown 10001:10001 "$(podman volume inspect dinnerbell-test_dinnerbell-data --format '{{.Mountpoint}}')"
   ```

   With rootful podman, run the `chown` as root, without `podman unshare`.

3. Put the files back, and start test. If you wrote new secret files for the empty instance, delete those four first.

   ```sh
   mv -f secrets-test/aside/.env.test .env.test
   for name in SECRET_KEY OIDC_CLIENT_SECRET SLACK_BOT_TOKEN SLACK_APP_TOKEN; do
       file="DINNERBELL_$name"
       [ ! -e "secrets-test/aside/$file" ] || mv "secrets-test/aside/$file" secrets-test/
   done
   deploy/dinnerbell-test up -d
   ```

4. Check that test shows its old data, then delete the export: `rm -r secrets-test/aside`.

## Discard a call and start again

On test, you can throw a call away to test the same slot and day again. These controls work only while `DINNERBELL_INSTANCE_LABEL` is set.

- **On the web:** as an admin, select **Discard (test)** on the call's card, check what the confirmation page deletes, and select **Discard (test)** again.
- **In Slack:** as an admin, `/dinnerbell-test discard` discards today's dinner call. Add `breakfast` or `lunch`, and `tomorrow` or a date such as `2026-10-24`.
- **On the host:** run `deploy/dinnerbell-test run --rm dinnerbell discard-call 12`, where `12` is the ID in the call's address, `/events/12`. It shows what it deletes and asks you to type `discard`; `--yes` skips the question.

Discarding deletes the call and everything in it, including the meal it logged, its feedback, and its unsent notifications. You can't undo it, and IDs are never reused. Its Slack messages change to "Discarded (test)", with no buttons.

On test, you can also start a called-off call again at any time that day, on the web, in App Home, or with `/dinnerbell-test call`. On production, **Start dinner again** works only until two hours after the usual meal time.

## Promote a release

Use this checklist for every release: it runs the exact release on a fresh copy of production's data. Replace `X.Y.Z` with the new release, and note the release production runs now.

1. Read the release's **Upgrade notes** in [CHANGELOG.md](../CHANGELOG.md).
2. Check out the new release, so the rehearsal uses its `compose.yaml` and `deploy/dinnerbell-test`. In a bundle, download, check, and extract the new bundle instead, as in step 3 of the [bundle upgrade](install.md#upgrade). Production keeps running until step 10.

   ```sh
   git fetch --tags
   git checkout vX.Y.Z
   ```

3. Pull the release and [verify its digest](backup-and-upgrade.md#verify-an-image). Don't go on if verification fails.

   ```sh
   DINNERBELL_TAG=X.Y.Z deploy/dinnerbell-test pull
   ```

4. In production, [back up now](backup-and-upgrade.md#back-up-now). Note the file name, and copy the backup off the host.
5. Follow steps 1 to 4 of [Copy production data into test](#copy-production-data-into-test) with that backup.
6. Scrub the copy and start test on the release, so the scrub migrates the copy exactly as production's upgrade will.

   ```sh
   DINNERBELL_TAG=X.Y.Z deploy/dinnerbell-test run --rm dinnerbell scrub-test --keep you@example.com
   DINNERBELL_TAG=X.Y.Z deploy/dinnerbell-test up -d
   ```

7. Check for the TEST banner, `X.Y.Z` in the footer, and `"status":"ok"` from `/healthz`.
8. Rehearse a call: start one on **Today** or with `/dinnerbell-test call`, answer, vote, and let it reach a decision. With Slack, check that nobody outside the test channel was notified.
9. Optional: if production recorded something new during the rehearsal, such as a call or a meal, [back up now](backup-and-upgrade.md#back-up-now) again, and use that backup if you roll back.
10. Upgrade production. Check that the digest it pulls equals the one you verified, or pin it in a `compose.override.yaml`.

    ```sh
    podman-compose pull
    podman-compose down && podman-compose up -d
    ```

    With secrets in files, add `-f compose.yaml -f compose.secrets.yaml` to each command, then `-f compose.override.yaml` if you have one ([Run compose with secret files](setup.md#run-compose-with-secret-files)).

11. Check production's footer and `/healthz`.
12. Stop test: `deploy/dinnerbell-test down`.

If the rehearsal fails, stop test, and check out (or extract) the release production runs; production hasn't changed. If production misbehaves after step 10, [roll back](backup-and-upgrade.md#roll-back) with the newest `pre-upgrade-*` or `pre-migrate-*` backup. If the host reboots during the rehearsal with `dinnerbell-test.service` enabled, test restarts on its default tag, so start again from step 5.

## Troubleshoot the test instance

| Symptom | Cause | Fix |
|---|---|---|
| Test doesn't mention or message someone in Slack | Test notifies only members of the test channel, and counts withheld messages in `slack_dms_dropped`. If the log mentions a missing scope, it notifies no one. | Invite the person to the test channel. For a missing scope, paste `deploy/slack-app-manifest.test.yaml` again under **App Manifest**, and reinstall the app. |
| Port 8014 accepts connections but never answers | Dinnerbell stops at start, usually on a setting in `.env.test`, and compose restarts it in a loop. | Read why with `deploy/dinnerbell-test logs dinnerbell`, fix `.env.test`, then run `deploy/dinnerbell-test down` and `deploy/dinnerbell-test up -d`. |

## Docker

With Docker, put `DINNERBELL_COMPOSE="docker compose"` in front of each `deploy/dinnerbell-test` command, and use `docker` for `podman`: `docker volume inspect` checks a volume, and `init` runs without `--userns keep-id`. If production keeps its secrets in files, run `deploy/dinnerbell-test` with `sudo`, so it can check that test doesn't share them.
