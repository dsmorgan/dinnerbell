# ADR 0015: Slack is optional, and the web app can carry everything

| | |
|---|---|
| Status | Accepted |
| Date | 2026-12-27 |
| Amends | [ADR 0001](0001-slack-first-channel.md) (Slack is the first channel, no longer a required one), [ADR 0002](0002-oidc-sign-in.md) (a sign-in provider is optional), [ADR 0010](0010-optional-web-app.md) (the web app isn't always optional) |
| Issue | [#503](https://github.com/dsmorgan/dinnerbell/issues/503) |

## Context

ADR 0001 chose Slack because web push asked too much of a family. Since then the web app has gained push notifications, sign-in with a code, and every action a call needs. A household that wants only that still had to create a Slack workspace, an app, and three tokens, or at least a sign-in provider, before Dinnerbell would start.

One gap was real: codes come from an admin, and the first admin had no way in without a provider.

## Decision

**The settings say whether a household uses Slack.** If the bot token, the app token, and the channel are all empty, it doesn't. If only some are set, that's a mistake, and Dinnerbell warns about it as before. There is no separate switch to disagree with them.

**The sign-in provider is optional, and all or nothing.** The issuer, the client ID, and the client secret are all set, or none is. With none, a one-time code is the only way to sign in.

**The first code comes from the host.** `dinnerbell admin code EMAIL` prints a code for an active admin, never for anyone else. It's the ordinary code: once, for 15 minutes, stored as a hash. It isn't logged, and the audit row has no actor. It's also the way back in for an admin who is locked out.

**Without a provider, the web app is always on.** Dinnerbell turns it on at start, and the switch can't turn it off, because that would lock everyone out. With a provider but no Slack, a new household starts with it on, and an admin can turn it off.

**Without Slack, everyone is on the web app.** A Slack link and a **Notifications** choice left from before stay stored but don't count, so a member who chose **Slack** gets pushes instead of silence. If Slack comes back, so do the link and the choice.

**Pages don't mention Slack to a household that doesn't use it.** The monthly recap, which only Slack posted, also shows on **Stats** > **Recap** and pushes to members on the web app, on every install (#507): they may not read the channel. Badge posts and schedule changes get no new place: Stats and Schedule already show them.

## Reasoning

- **A command instead of a code in the log.** Printing the first code at start is less work for the admin, but logs get shipped, kept, and pasted into issues, and a code there is a way in. Whoever can run the command already has the database.
- **A command instead of a setup page.** A page that makes the first visitor an admin is a race with everyone else who can reach the hostname.
- **Derived, not migrated.** Whether Slack counts is read from the settings each time members load. Clearing links when Slack goes would lose what an admin set by hand, for a change that may be a typo.
- **No second provider in place of Slack.** Google and others still work, but asking for an OAuth client is the same kind of setup step this removes.

## Consequences

- An install with Slack behaves as before, apart from the recap's tab and push. No migration.
- Without Slack, a member who hasn't turned on notifications hears nothing. **Today** tells them so, and there's no channel to fall back on. It also says when the web app is off and nothing is sent.
- Without a provider, an admin gives each member their first code, and another when a phone loses its sign-in. A signed-in member can make their own for a second device.
- If the only admin is signed out, getting back in takes a shell on the host.
- Web push on an iPhone still needs the Home Screen install, which is the reason ADR 0001 gave for Slack. Slack stays supported for households that prefer it.
