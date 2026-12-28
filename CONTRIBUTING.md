# Contributing to Dinnerbell

Thanks for helping. Dinnerbell is licensed under [AGPL-3.0-or-later](LICENSE), and every contribution is accepted under the same license.

## Sign your commits (Developer Certificate of Origin)

Every commit must carry a `Signed-off-by` line. By adding it, you certify the [Developer Certificate of Origin 1.1](https://developercertificate.org/): you wrote the change, or otherwise have the right to submit it under the project's license.

Add the line automatically with `-s`:

```sh
git commit -s -m "Explain what changed and why"
```

The line uses your configured `user.name` and `user.email`:

```
Signed-off-by: Your Name <you@example.com>
```

Merge commits need the line too. To sign off commits you already made on a branch, run `git rebase --signoff origin/main`, then push with `--force-with-lease`. The rebase also drops merge commits, which `main` doesn't accept anyway, because it requires linear history.

The `dco` check fails a pull request with any commit that lacks a `Signed-off-by` line for its author's email.

## Set up

You need Python 3.12 and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
uv run pytest
```

## Before you open a pull request

Run the checks CI runs:

```sh
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest -n auto --cov
docker build -f Containerfile -t dinnerbell .
```

CI also runs `pip-audit` on the locked dependencies.

If you change `compose.yaml`, `compose.secrets.yaml`, `deploy/`, `scripts/build-bundle.sh`, or an env example, also run `scripts/check-compose.sh` (it needs Docker and jq, and checks podman-compose too when it's installed) and `shellcheck deploy/dinnerbell-test deploy/check-secrets scripts/check-compose.sh scripts/build-bundle.sh`.

## Write tests that stay fast and parallel

CI runs the suite on every CPU with [pytest-xdist](https://pytest-xdist.readthedocs.io/) (`-n auto`), and the `check` job gates every merge, so keep each test quick and independent:

- **Never wait a fixed time.** Move time with the `clock` fixture (`FakeClock`) or a `now=` argument. When a test must wait for a background task, poll for the state it expects, and give up after a generous deadline, such as 10 seconds: a passing test returns as soon as the state holds, so only a failing test pays for the deadline.
- **Count work instead of timing it.** A test that asserts something finished within a time budget fails on a slow or busy runner. To show that code stops early, count the calls it makes instead, as `tests/test_catalog_file.py` does for the YAML loader.
- **Keep tests xdist-safe.** Each worker is a separate process with its own temporary directories. Write files only under `tmp_path`, never bind a fixed port, and never rely on another test's leftovers or on running in a particular order.
- **Take a database from the `migrated` fixture.** It copies a database that was migrated once per worker, which is much faster than migrating per test. Call `run_migrations` yourself only when the test is about migrations.

A few tests run `app.js` itself, in [Node](https://nodejs.org/) with a small stand-in for a browser (`tests/support/browser.py`). They need no packages. Without Node on your path, they're skipped on your machine, and fail in CI.

CI splits the suite into eight shards that run in parallel jobs, then merges their coverage in `check`. To run one shard yourself, run `uv run pytest $(uv run python -m tests.support.shard 2/8)` (shard 2 of 8); the coverage floor applies only to the merged total, so add `--cov-fail-under=0` to a single shard with `--cov`. To re-run CI, use "Re-run all jobs": re-running only a failed shard replaces that shard's coverage file, and `check` has to run again to merge it.

To debug a single test with `breakpoint()` or `--pdb`, run it without workers: `uv run pytest -n 0 tests/test_x.py::test_y`. To find slow tests, add `--durations=20`.

[CLAUDE.md](CLAUDE.md) lists the project conventions: layers and import rules, license headers, and the migration workflow. They apply to people and agents alike.

## What 1.0 promises

**This takes effect at 1.0.** Until then, a minor release can change anything here, and its **Upgrade notes** say what to do.

From 1.0, minor and patch releases keep these working as they are; only a major release can break them:

- **Settings:** the `DINNERBELL_*` settings in [docs/configuration.md](docs/configuration.md), with their names, meanings, and defaults. A new setting is optional, and its default keeps the old behavior. The flag names in `DINNERBELL_FEATURES` aren't promised.
- **Compose files and the install bundle:** `compose.yaml`, `compose.build.yaml`, `compose.secrets.yaml`, and the bundle in [docs/install.md](docs/install.md), with the service name, data volume, port, and secret file names.
- **The data volume:** the database at `/data/dinnerbell.db`, backups in `/data/backups/`, the backup file names in [Back up](docs/backup-and-upgrade.md#back-up), and UID 10001 as their owner.
- **Backups:** a backup restores into the release that wrote it, which then upgrades like any other install.
- **Sign-ins:** with the same secret key, sessions, devices' notifications, and unused sign-in codes survive a minor upgrade.
- **Commands:** the `dinnerbell` commands and options in these docs, except `slack preview` and the ones only for a test instance. A command exits with 0 when it succeeds, and with another status when it doesn't. What it prints, and the questions `init` asks, can change; `catalog export` writes a catalog file.
- **Files in `deploy/`:** `dinnerbell-test`, `check-secrets`, and the systemd units keep their names, options, and documented variables. A Slack app set up from one of the manifests keeps working.
- **The catalog file format** in [docs/catalog-format.md](docs/catalog-format.md): a file that imports today still imports.
- **The documented `/healthz` keys** in [Check /healthz](docs/troubleshooting.md#check-healthz), with their names and meanings, and its HTTP status: 200, or 503 on `error`.
- **Addresses that other things point to:** `/`, `/healthz`, the sign-in pages `/auth/callback` and `/auth/code`, a call's page, `/events/ID`, and the installed app's `/manifest.webmanifest` and `/sw.js`. Other pages that messages and notifications link to can move, but their old links keep working or redirect.
- **Images:** `ghcr.io/dsmorgan/dinnerbell`, for `linux/amd64`, with the tags `X.Y.Z`, `X.Y`, and `latest`. The image behind `X.Y.Z` never changes.

A minor release after 1.0 can, with **Upgrade notes** that say what to do:

- Add migrations, which run on their own at startup after a checked backup.
- Add optional settings, commands, `/healthz` keys, and catalog fields.
- Add Slack scopes or events, only for a new feature you can leave off.
- Change what members see: pages, messages, ranking, and badges.

Log lines, the database schema, the Python modules, and the page addresses not listed here aren't promised; they can change in any release.

**Upgrades go one minor release at a time.** Each release upgrades an install that runs the minor release before it, or an earlier patch of the same one: 1.2 upgrades any 1.1. Skipping a minor release isn't tested or promised to work. Everyone goes through 1.0: it upgrades any release since 0.2.0, and 1.1 and later upgrade only installs that already run 1.0 or later. A patch release adds no migrations.

An older release can't open a newer release's database. To go back, restore the backup taken before the upgrade ([Roll back](docs/backup-and-upgrade.md#roll-back)).

## Release

Releases follow [Semantic Versioning](https://semver.org/), and [CHANGELOG.md](CHANGELOG.md) lists every change. A merge to `main` publishes the `main` and short-SHA image tags. Only a plain `vX.Y.Z` tag publishes a release, as `X.Y.Z`, `X.Y`, and `latest`; there are no pre-release tags. Cut a patch release when the nightly image scan fails, and at least monthly otherwise.

1. On a branch, open a release pull request titled "Release X.Y.Z" that changes only these:
   - `__version__` in `src/dinnerbell/__init__.py`.
   - `version` in `pyproject.toml`, then run `uv lock` to update the version recorded in `uv.lock`.
   - The default tag in `compose.yaml`: `${DINNERBELL_TAG:-X.Y.Z}`. Production checks out the release tag, so its `compose.yaml` always names the matching image.
   - `CHANGELOG.md`: retitle `[Unreleased]` to `[X.Y.Z] - YYYY-MM-DD`, check that it has **Upgrade notes**, add a new empty `[Unreleased]` section above it, add the link `[X.Y.Z]: https://github.com/dsmorgan/dinnerbell/releases/tag/vX.Y.Z` at the bottom, and point `[Unreleased]` at `https://github.com/dsmorgan/dinnerbell/compare/vX.Y.Z...HEAD`.
2. Merge it once CI passes, `compose` included: it isn't required to merge, but a tag doesn't publish without it. If the `Containerfile` pins a Debian package from security updates, check first that it still installs: a tag builds without cache, so a version Debian has replaced fails the release.
3. Tag the release commit on `main`, and push the tag. Check that `git log -1` shows the release commit before you tag. CI builds, scans, publishes, and attests the image.

   ```sh
   git switch main && git pull
   git tag -a vX.Y.Z -m "Dinnerbell X.Y.Z"
   git push origin vX.Y.Z
   gh run watch "$(gh run list --branch vX.Y.Z --limit 1 --json databaseId --jq '.[0].databaseId')"
   ```

4. Verify the published image. Copy its digest (`sha256:...`) from the `publish` job summary of the tag's CI run.

   ```sh
   gh attestation verify oci://ghcr.io/dsmorgan/dinnerbell:X.Y.Z \
     --repo dsmorgan/dinnerbell \
     --signer-workflow dsmorgan/dinnerbell/.github/workflows/ci.yml \
     --source-ref refs/tags/vX.Y.Z
   ```

   A release's digest never changes. Never re-run a release's workflow or move its tag; `publish` refuses to replace a published release. If the tag's run fails, or something is wrong with the release, cut X.Y.Z+1. The `scan-published` job is an alarm, not a gate: it scans the image after it's pushed, and a finding there also calls for X.Y.Z+1.

5. Download the install bundle (`dinnerbell-X.Y.Z.tar.gz` and its `.sha256`, see [docs/install.md](docs/install.md)) that the tag's `release-bundle` job attested, and verify it.

   ```sh
   bundle=$(mktemp -d)
   run=$(gh run list --repo dsmorgan/dinnerbell --workflow ci.yml --branch vX.Y.Z --event push --limit 1 \
     --json databaseId --jq '.[0].databaseId')
   gh run download "$run" --repo dsmorgan/dinnerbell --name dinnerbell-X.Y.Z --dir "$bundle"
   (cd "$bundle" && shasum -a 256 -c dinnerbell-X.Y.Z.tar.gz.sha256)
   gh attestation verify "$bundle/dinnerbell-X.Y.Z.tar.gz" \
     --repo dsmorgan/dinnerbell \
     --signer-workflow dsmorgan/dinnerbell/.github/workflows/ci.yml \
     --source-ref refs/tags/vX.Y.Z
   ```

6. Create the GitHub release from the changelog section, with the digest appended and the bundle attached. Releases are immutable, so attach the bundle now: nothing can be added after `gh release create` publishes it. If the bundle is missing or doesn't verify, don't publish the release; cut X.Y.Z+1.

   ```sh
   notes="${TMPDIR:-/tmp}/dinnerbell-X.Y.Z.md"
   awk '/^## \[X.Y.Z\]/{f=1; next} /^## /{f=0} f' CHANGELOG.md > "$notes"
   printf '\n### Image\n\n`ghcr.io/dsmorgan/dinnerbell:X.Y.Z@sha256:...`\n' >> "$notes"
   gh release create vX.Y.Z --title "X.Y.Z" --notes-file "$notes" \
     "$bundle/dinnerbell-X.Y.Z.tar.gz" "$bundle/dinnerbell-X.Y.Z.tar.gz.sha256"
   ```

7. Promote the release to production with the checklist in [docs/test-instance.md](docs/test-instance.md#promote-a-release).

## Update the vendored htmx

HTMX is vendored at `src/dinnerbell/web/static/htmx-X.Y.Z.min.js`, and `tests/test_vendored_assets.py` checks its SHA-256 against the npm release, so a changed file fails CI. To update it:

```sh
cd "$(mktemp -d)" && npm pack htmx.org@X.Y.Z && tar xzf htmx.org-X.Y.Z.tgz
shasum -a 256 package/dist/htmx.min.js
```

Copy `package/dist/htmx.min.js` to `src/dinnerbell/web/static/htmx-X.Y.Z.min.js` and delete the old file. Then change the version in `HTMX_FILE` (`src/dinnerbell/web/render.py`), the version and hash in `tests/test_vendored_assets.py`, the paths in `tests/test_csrf_and_headers.py`, and the line in CLAUDE.md. Never edit the file by hand.

## Update the vendored Figtree

Figtree, the web pages' font, is vendored under `src/dinnerbell/web/static/fonts/` from the npm package `@fontsource-variable/figtree`: one variable `.woff2` for the latin subset, one for latin-ext, and the package's `LICENSE` (SIL Open Font License 1.1) as `Figtree-OFL-1.1.txt`. `tests/test_vendored_assets.py` checks their SHA-256 against the npm release. To update them:

```sh
cd "$(mktemp -d)" && npm pack @fontsource-variable/figtree@X.Y.Z && tar xzf fontsource-variable-figtree-X.Y.Z.tgz
shasum -a 256 package/files/figtree-latin-wght-normal.woff2 package/files/figtree-latin-ext-wght-normal.woff2 package/LICENSE
```

Copy each file to `src/dinnerbell/web/static/fonts/figtree-X.Y.Z-<subset>-wght-normal.woff2`, copy `package/LICENSE` over `Figtree-OFL-1.1.txt`, and delete the old font files. Then change the file names and the `unicode-range` lines in the `@font-face` rules at the top of `app.css` (the package's `wght.css` has them), the version in the comment above those rules, the version and hashes in `tests/test_vendored_assets.py`, and the line in CLAUDE.md. Never edit the files by hand.

## Secure your GitHub account

If you maintain a fork or cut releases, an attacker who takes over your GitHub account can publish an image your host pulls.

1. Use a passkey or a hardware security key as your two-factor method, and remove SMS as a fallback.
2. Watch the repository with **Custom** > **Security alerts**, to hear about Dependabot alerts, code scanning alerts, and private vulnerability reports.
3. In **Settings** > **Notifications** > **System** > **Actions**, select **Email** and **Only notify for failed workflows**, so a failed nightly image scan reaches your inbox.

GitHub sends a scheduled workflow's failure notice to whoever last changed its `cron` line, so if someone else edits the schedule in `scan-release.yml`, `pip-audit.yml`, or `scorecard.yml`, the notices go to them.

## What CI enforces

The `main` ruleset requires a pull request, and the checks marked **Yes**, before a merge. An admin can bypass them only through a pull request, for emergencies.

| Check | Workflow | What it does | Required to merge |
|---|---|---|---|
| `check` | `ci.yml` | Lint, type checks, tests with at least 90% coverage, and `pip-audit`. | Yes |
| `image` | `ci.yml` | Builds the image, runs a smoke test against `/healthz`, and scans it with Grype: a fixable HIGH or CRITICAL finding fails it. | Yes |
| `compose` | `ci.yml` | Checks the compose files with podman-compose and Docker, the `deploy/` scripts and systemd units, and that the install bundle builds. | No, but nothing publishes unless it passes |
| `dependency-review` | `dependency-review.yml` | Fails a PR that adds a dependency with a known moderate or worse vulnerability. | Yes |
| `dco` | `dco.yml` | Fails a PR with any commit, merges included, that lacks a `Signed-off-by` for its author's email. Only Dependabot's own commits in its own PRs are exempt. See [Sign your commits](#sign-your-commits-developer-certificate-of-origin). | Yes |
| CodeQL | Default setup | Scans Python, JavaScript, and the workflows. | Yes |
| Release scan | `scan-release.yml` | Scans the image tagged `latest` with Grype every night. A fixable HIGH or CRITICAL finding fails the run: cut a patch release. | No (scheduled) |
| `pip-audit` | `pip-audit.yml` | Audits the locked Python dependencies every Monday. | No (scheduled) |
| Scorecard | `scorecard.yml` | Rates the repository's supply-chain practices every Monday and on each push to `main`. Treat the score as a checklist, not a target. | No (scheduled) |
| Dependabot | `.github/dependabot.yml` | Opens grouped update PRs for Python, Actions, base images, and CI's BuildKit image every Monday, waiting 7 days after a release, plus security fixes for Python and Actions; Grype covers base images. Nothing auto-merges. | Its PRs pass the same checks |

Every workflow pins its actions by commit SHA and grants each job only the token permissions it needs. The repository allows only GitHub-owned actions plus `astral-sh`, `docker`, `anchore`, and `ossf` actions.

A pull request runs the workflows from its own branch, so a PR can change what its checks do. Outside contributors' runs wait for your approval: read any diff under `.github/` before you approve a run or merge.

GitHub disables a public repository's scheduled workflows after 60 days without activity, which stops the nightly scan without a failed run. `scripts/verify-github-settings.sh` reads the repository's settings, disabled workflows included, and exits non-zero if any differs from what the repository's settings should be. To turn a workflow back on, run `gh workflow enable scan-release.yml`, or select **Enable workflow** on its page in the **Actions** tab.

## Report a security problem

Don't open a public issue. Follow [SECURITY.md](SECURITY.md).
