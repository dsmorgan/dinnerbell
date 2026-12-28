# Install Dinnerbell

This guide installs Dinnerbell from a release bundle, without cloning the repository. The [setup guide](https://github.com/dsmorgan/dinnerbell/blob/main/docs/setup.md) explains each step in detail.

You need:

- A Linux host with podman and podman-compose 1.0.6 or later, or Docker with the compose plugin. Run every command as the same user. The image runs only on 64-bit x86 (`linux/amd64`), not on ARM, such as a Raspberry Pi.
- A public HTTPS hostname that a reverse proxy or tunnel, such as Pangolin, forwards to the host.
- Optional: a Slack workspace, and an account in it whose email address becomes the admin email. Without Slack, your household uses Dinnerbell's [web app](https://github.com/dsmorgan/dinnerbell/blob/main/docs/members.md#the-web-app) and signs in with one-time codes. You can [add Slack later](https://github.com/dsmorgan/dinnerbell/blob/main/docs/setup.md#add-slack-later).

## Install

1. Download the bundle and its checksum, and check it. Replace `X.Y.Z` with the newest version on the [releases page](https://github.com/dsmorgan/dinnerbell/releases).

   ```sh
   VERSION=X.Y.Z
   base="https://github.com/dsmorgan/dinnerbell/releases/download/v$VERSION"
   curl -fL -O "$base/dinnerbell-$VERSION.tar.gz" -O "$base/dinnerbell-$VERSION.tar.gz.sha256"
   sha256sum -c "dinnerbell-$VERSION.tar.gz.sha256"
   ```

2. Optional: with the [GitHub CLI](https://cli.github.com/), check that this repository's CI built the bundle from the release tag.

   ```sh
   gh attestation verify "dinnerbell-$VERSION.tar.gz" --repo dsmorgan/dinnerbell \
     --signer-workflow dsmorgan/dinnerbell/.github/workflows/ci.yml --source-ref "refs/tags/v$VERSION"
   ```

3. Extract it. Keep the directory name `dinnerbell`, because compose names the data volume after it.

   ```sh
   tar xzf "dinnerbell-$VERSION.tar.gz" && cd dinnerbell
   ```

4. Only if you use Slack: create the Slack app. In your household's Slack workspace, create a channel such as `#dinnerbell-channel`, named apart from the bot. At [api.slack.com/apps](https://api.slack.com/apps), select **Create New App** > **From a manifest**, paste `deploy/slack-app-manifest.yaml`, and replace `dinnerbell.example.com` with your hostname. Create an app-level token with the `connections:write` scope, install the app, and invite it to the channel with `/invite @Dinnerbell`. [Sections 1 to 7 of the setup guide](https://github.com/dsmorgan/dinnerbell/blob/main/docs/setup.md#1-create-the-slack-workspace-and-channel) show each screen.

5. Write `.env` with `dinnerbell init`. It asks for your hostname, whether you use Slack, your admin email, time zone, and household name, and, with Slack, the Slack app's values. Without Slack, answer `no`; the admin email can then be any address of yours, and Dinnerbell sends nothing to it. Type your own time zone: Enter keeps the suggested `America/New_York`. After the first start, [`set-timezone`](https://github.com/dsmorgan/dinnerbell/blob/main/docs/configuration.md#change-the-name-or-time-zone) changes it, not `.env`. `init` hides secrets as you type, generates the secret key, writes `.env` with mode 600, and checks it. To skip a Slack value, press Enter and fill it in `.env` before you start.

   ```sh
   podman run --rm -it --userns keep-id --user "$(id -u):$(id -g)" -v "$PWD:/out:z" \
     "ghcr.io/dsmorgan/dinnerbell:$VERSION" init --output /out/.env
   ```

   With rootful podman, leave out `--userns keep-id`. With Docker: `docker run --rm -it --user "$(id -u):$(id -g)" -v "$PWD:/out:z" "ghcr.io/dsmorgan/dinnerbell:$VERSION" init --output /out/.env`

6. Point your reverse proxy or tunnel at port 8013 on this host, with the proxy's own sign-in turned off: Dinnerbell signs people in itself. Compose publishes the port on `127.0.0.1`; if the proxy runs on another host or in a container network, set `DINNERBELL_BIND` in `.env` to this host's LAN address. For Pangolin, see [section 8](https://github.com/dsmorgan/dinnerbell/blob/main/docs/setup.md#8-expose-dinnerbell-through-your-reverse-proxy).

7. Start Dinnerbell.

   ```sh
   podman-compose up -d
   ```

   With Docker: `docker compose up -d`

8. Sign in. `https://<your hostname>/healthz` shows `"status":"ok"` once Dinnerbell runs.

   **Without Slack,** get a sign-in code for your admin email. With Docker, use `docker compose`.

   ```sh
   podman-compose exec dinnerbell dinnerbell admin code you@example.com
   ```

   Within 15 minutes, open your URL, select **Sign in with a code**, and type the code from the `Sign-in code:` line. Then [add each household member](https://github.com/dsmorgan/dinnerbell/blob/main/docs/members.md#add-a-member-without-slack) on **Admin** > **Members**, and give each one a code. They add Dinnerbell to their phone's Home Screen, sign in there, and turn on notifications. Do the same on your own phone, with a code from **Preferences** > **Devices**.

   **With Slack,** open your URL, select **Sign in with Slack**, and add your household on **Admin** > **Members**. Once the bot connects, `/healthz` also shows `"slack":"connected"`. Then [onboard your family](https://github.com/dsmorgan/dinnerbell/blob/main/docs/setup.md#11-onboard-family-members).

9. [Load the catalog](https://github.com/dsmorgan/dinnerbell/blob/main/docs/setup.md#12-load-the-catalog), your list of restaurants and home meals.

## Upgrade

1. Go through each minor release in turn, as [Upgrade one minor release at a time](https://github.com/dsmorgan/dinnerbell/blob/main/docs/backup-and-upgrade.md#upgrade-one-minor-release-at-a-time) explains, and read each one's **Upgrade notes**. They say when `.env` needs a new setting.
2. [Back up now](https://github.com/dsmorgan/dinnerbell/blob/main/docs/backup-and-upgrade.md#back-up-now).
3. In the directory that holds `dinnerbell`, download and check the new bundle as in steps 1 and 2, then extract it over the old one. That replaces the bundle's files, including `compose.yaml`, which names the new image, and leaves `.env`, `.env.test`, `secrets/`, `secrets-test/`, and `compose.override.yaml` alone. Keep your own changes in `compose.override.yaml`, never in the bundle's files.
4. Pull the new image and recreate the service. If you pinned a digest in `compose.override.yaml`, update or remove the pin first, or you keep the old image.

   ```sh
   cd dinnerbell && podman-compose pull && podman-compose down && podman-compose up -d
   ```

   With Docker: `cd dinnerbell && docker compose pull && docker compose down && docker compose up -d`

   With secrets in files, add `-f compose.yaml -f compose.secrets.yaml` to each command, and `-f compose.override.yaml` last if you have one, as [Run compose with secret files](https://github.com/dsmorgan/dinnerbell/blob/main/docs/setup.md#run-compose-with-secret-files) shows.

## Options

- **Web app, with Slack:** to let members also install Dinnerbell on their phone, get push notifications, or sign in with a code, turn on **Admin** > **Web app**. Without Slack, it's on from the start. See [The web app](https://github.com/dsmorgan/dinnerbell/blob/main/docs/members.md#the-web-app).
- **Backups:** Dinnerbell backs up its database every night inside its data volume. Copy the backups off the host, as [Back up and upgrade](https://github.com/dsmorgan/dinnerbell/blob/main/docs/backup-and-upgrade.md#copy-backups-off-the-host) shows.
- **Other settings:** see the [configuration reference](https://github.com/dsmorgan/dinnerbell/blob/main/docs/configuration.md).
- **Secrets in files:** to keep the secrets out of `.env`, see [Keep secrets in files](https://github.com/dsmorgan/dinnerbell/blob/main/docs/setup.md#keep-secrets-in-files). After that, every compose command needs `-f compose.yaml -f compose.secrets.yaml`.
- **Start at boot:** with podman, Dinnerbell stays down after a reboot until you start it. The bundle's `deploy/dinnerbell.service` starts it at boot; rootful Docker needs nothing. See [Start at boot](https://github.com/dsmorgan/dinnerbell/blob/main/docs/setup.md#start-at-boot).
- **Assistant:** to turn on the optional Anthropic assistant, see [The assistant](https://github.com/dsmorgan/dinnerbell/blob/main/docs/configuration.md#the-assistant).
- **Test instance:** run step 5 with `init --test --output /out/.env.test`. It writes the test settings and refuses production's secrets from `.env`. Start test with `deploy/dinnerbell-test up -d`, on port 8014; the bundle's script runs the bundle's release. See [Run a test instance](https://github.com/dsmorgan/dinnerbell/blob/main/docs/test-instance.md).
- **Switch to a git clone, or from one:** see [Switch between a clone and the bundle](https://github.com/dsmorgan/dinnerbell/blob/main/docs/switch-install.md#switch-between-a-clone-and-the-bundle).
