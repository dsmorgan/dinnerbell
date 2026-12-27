# Install Dinnerbell

This guide installs Dinnerbell from a release bundle, without cloning the repository. The [setup guide](https://github.com/dsmorgan/dinnerbell/blob/main/docs/setup.md) explains each step in detail.

You need:

- A Linux host with podman and podman-compose 1.0.6 or later, or Docker with the compose plugin. Run every command as the same user.
- A public HTTPS hostname that a reverse proxy or tunnel, such as Pangolin, forwards to the host.
- A Slack account, whose email address becomes the admin email. Slack is optional: without it, skip step 4, answer `no` when `dinnerbell init` asks about Slack, and sign in as step 8 shows.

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

4. Create the Slack app. In your household's Slack workspace, create a channel such as `#dinnerbell-channel`, named apart from the bot. At [api.slack.com/apps](https://api.slack.com/apps), select **Create New App** > **From a manifest**, paste `deploy/slack-app-manifest.yaml`, and replace `dinnerbell.example.com` with your hostname. Create an app-level token with the `connections:write` scope, install the app, and invite it to the channel with `/invite @Dinnerbell`. [Sections 1 to 7 of the setup guide](https://github.com/dsmorgan/dinnerbell/blob/main/docs/setup.md#1-create-the-slack-workspace-and-channel) show each screen.

5. Write `.env` with `dinnerbell init`. It asks for your hostname, whether you use Slack, your admin email, time zone, household name, and the Slack app's values, and hides secrets as you type. Type your own time zone: Enter keeps the suggested `America/New_York`, and you can't change it after the first start. It generates the secret key, writes `.env` with mode 600, and checks it. To skip a Slack value, press Enter and fill it in `.env` later.

   ```sh
   podman run --rm -it --userns keep-id --user "$(id -u):$(id -g)" -v "$PWD:/out:z" \
     "ghcr.io/dsmorgan/dinnerbell:$VERSION" init --output /out/.env
   ```

   With Docker: `docker run --rm -it --user "$(id -u):$(id -g)" -v "$PWD:/out:z" "ghcr.io/dsmorgan/dinnerbell:$VERSION" init --output /out/.env`

6. Point your reverse proxy or tunnel at port 8013 on this host, with the proxy's own sign-in turned off: Dinnerbell signs people in itself. Compose publishes the port on `127.0.0.1`; if the proxy runs on another host or in a container network, set `DINNERBELL_BIND` in `.env` to this host's LAN address. For Pangolin, see [section 8](https://github.com/dsmorgan/dinnerbell/blob/main/docs/setup.md#8-expose-dinnerbell-through-your-reverse-proxy).

7. Start Dinnerbell.

   ```sh
   podman-compose up -d
   ```

   With Docker: `docker compose up -d`

8. Open your URL, select **Sign in with Slack**, and add your household on **Admin** > **Members**. Once the bot connects, `https://<your hostname>/healthz` shows `"slack":"connected"`. Then [onboard your family](https://github.com/dsmorgan/dinnerbell/blob/main/docs/setup.md#11-onboard-family-members) and [load the catalog](https://github.com/dsmorgan/dinnerbell/blob/main/docs/setup.md#12-load-the-catalog).

   Without Slack, get a sign-in code for your admin email, then open your URL and select **Sign in with a code** within 15 minutes. With Docker, use `docker compose`. [Set up without Slack](https://github.com/dsmorgan/dinnerbell/blob/main/docs/setup.md#set-up-without-slack) shows the rest.

   ```sh
   podman-compose exec dinnerbell dinnerbell admin code <email>
   ```

## Upgrade

1. Read the **Upgrade notes** of every release between yours and the new one. They say when `.env` needs a new setting.
2. [Back up now](https://github.com/dsmorgan/dinnerbell/blob/main/docs/backup-and-upgrade.md#back-up-now).
3. In the directory that holds `dinnerbell`, download and check the new bundle as in steps 1 and 2, then extract it over the old one. That replaces the bundle's files, including `compose.yaml`, which names the new image, and leaves `.env`, `.env.test`, `secrets/`, `secrets-test/`, and `compose.override.yaml` alone. Keep your own changes in `compose.override.yaml`, never in the bundle's files.
4. Pull the new image and recreate the service. If you pinned a digest in `compose.override.yaml`, update or remove the pin first, or you keep the old image.

   ```sh
   cd dinnerbell && podman-compose pull && podman-compose down && podman-compose up -d
   ```

   With Docker: `cd dinnerbell && docker compose pull && docker compose down && docker compose up -d`

   With secrets in files, add `-f compose.yaml -f compose.secrets.yaml` to each command, and `-f compose.override.yaml` last if you have one, as [Run compose with secret files](https://github.com/dsmorgan/dinnerbell/blob/main/docs/setup.md#run-compose-with-secret-files) shows.

## Options

- **Web app:** to let members install Dinnerbell on their phone, get push notifications, or sign in without Slack, turn on **Admin** > **Web app**. See [The web app](https://github.com/dsmorgan/dinnerbell/blob/main/docs/members.md#the-web-app).
- **Backups:** Dinnerbell backs up its database every night inside its data volume. Copy the backups off the host, as [Back up and upgrade](https://github.com/dsmorgan/dinnerbell/blob/main/docs/backup-and-upgrade.md#copy-backups-off-the-host) shows.
- **Other settings:** see the [configuration reference](https://github.com/dsmorgan/dinnerbell/blob/main/docs/configuration.md).
- **Secrets in files:** to keep the secrets out of `.env`, see [Keep secrets in files](https://github.com/dsmorgan/dinnerbell/blob/main/docs/setup.md#keep-secrets-in-files). After that, every compose command needs `-f compose.yaml -f compose.secrets.yaml`, including the upgrade commands.
- **Start at boot:** with podman, Dinnerbell stays down after a reboot until you start it. The bundle's `deploy/dinnerbell.service` starts it at boot; rootful Docker needs nothing. See [Start at boot](https://github.com/dsmorgan/dinnerbell/blob/main/docs/setup.md#start-at-boot).
- **Assistant:** to turn on the optional Anthropic assistant, see [The assistant](https://github.com/dsmorgan/dinnerbell/blob/main/docs/configuration.md#the-assistant).
- **Test instance:** run step 5 with `init --test --output /out/.env.test`. It writes the test settings and refuses production's secrets from `.env`. Start test with `deploy/dinnerbell-test up -d`, on port 8014; the bundle's script runs the bundle's release. See [Run a test instance](https://github.com/dsmorgan/dinnerbell/blob/main/docs/test-instance.md).
- **Switch to a git clone, or from one:** see [Switch between a clone and the bundle](https://github.com/dsmorgan/dinnerbell/blob/main/docs/switch-install.md#switch-between-a-clone-and-the-bundle).
