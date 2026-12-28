# ADR 0010: An optional web app with push notifications, beside Slack

| | |
|---|---|
| Status | Accepted |
| Date | 2026-11-21 |
| Amended by | [ADR 0015](0015-optional-slack.md): the web app isn't always optional |
| Builds on | [ADR 0001](0001-slack-first-channel.md) (Slack stays the channel), [ADR 0002](0002-oidc-sign-in.md) (Slack sign-in stays) |
| Issue | [#138](https://github.com/dsmorgan/dinnerbell/issues/138), spec FR-53 and [6.15](../spec.md#615-web-app-and-push) |

## Context

Slack has a steep learning curve. The web app already does everything a call needs, but every nudge is a Slack message, and every member signs in with Slack.

ADR 0001 ruled out a native iPhone app. Since iOS 16.4, a site added to the Home Screen can receive web push without an Apple Developer account. As far as we've checked, the installed app shares no cookies with Safari, and links from Messages or Mail open in Safari, so a sign-in link or QR code would sign in Safari, not the app. The owner's rehearsal on a real iPhone confirms this before the issue closes.

The owner's constraints: the feature is optional and changes nothing until an admin turns it on, and a member can use Slack, the web app, or both.

## Decision

**An Admin switch, off by default.** While it's off, the push hook never runs, the manifest, service worker, and code sign-in routes answer 404, and Slack delivery is exactly as today. Turning it off deletes every push subscription.

**Each member chooses Slack, Web app, or Both.** Members who have a Slack user start on **Both**, so Slack is unchanged for them and a device they turn notifications on for gets pushes; members without one start on **Web app**. While the switch is on, Slack direct messages skip members on **Web app**, instead of failing because they have no Slack user. Channel posts still go to the channel.

**Push mirrors what Slack sends the member, through its own queue.** A web-app member gets a push for a named list of the direct messages Slack would send them and of the channel posts they'd act on, such as a call opening and the decision. Edits to Slack messages don't push, and neither do badges or the recap. Wherever Dinnerbell queues a notification on that list, it also queues push rows for the web-app members it concerns. The push queue has its own drainer and retries, and it drops a push the call has moved past instead of sending it late. The Slack outbox is unchanged, so an outage of either service never delays the other. A payload names the meal and what to do, and never another member's answer.

**Our own Web Push code.** Dinnerbell encrypts payloads per RFC 8291 with `cryptography`, signs VAPID tokens (RFC 8292) with `joserfc`, and sends them with `httpx`. Pushes use the Declarative Web Push format, which iOS 18.4 and later shows even if the service worker fails. That matters because Safari revokes permission after a push that shows nothing. The service worker handles Android and older iOS.

**The VAPID key comes from the secret key.** Dinnerbell derives the push key pair from `DINNERBELL_SECRET_KEY` with its own purpose string, apart from the CSRF and sign-in keys, so it needs no new secret and stores no key. Changing the secret key ends every push subscription. The sender deletes a subscription the push service rejects, and members tap **Turn on notifications** again.

**A typed one-time code signs in a device.** An admin creates a code for a member, or a member who is already signed in, such as with Slack on a laptop, creates one for themselves. The member types it into the installed app and confirms the name it shows, and that device gets an ordinary session. A member with no Slack account has only this way in. Members can see and sign out their devices, and an admin can sign out all of a member's devices. Sign in with Slack is unchanged.

## Reasoning

- **Off means off.** With the switch off, no push code runs and Slack delivery takes no new branch, so Slack-only installs can't regress.
- **A typed code works on an iPhone.** A second OIDC provider sends the member to its own page, and the redirect back can land in Safari. Passkeys still need a first sign-in and add the most code. A member with Slack doesn't need the admin at all.
- **A separate queue keeps Slack's guarantees.** The outbox orders rows per event because Slack messages are edited and threaded. Pushes are neither, and sharing Slack's queue would let one service's outage block the other.
- **Deriving the key avoids a new secret.** A stored key would sit in every backup beside the subscriptions it reaches, and a new secret would add a setup step even for installs that never turn this on.
- **Our own code over pywebpush.** pywebpush is synchronous and pulls in three more packages. RFC 8291 is short on the libraries Dinnerbell already uses.

## Consequences

- Apple's and Google's push services see when each subscribed device gets a push, and how big it is, but not what it says. The **Get the app** page says so.
- The host needs outbound HTTPS to the push services.
- A web-only member has no Slack buttons, App Home, slash command, or badge art in posts. The web pages already cover a call.
- The service worker must be served from the site root with its own headers, not from `/static`, because of its scope and the CSP that `/static` gets.
- Before the issue closes, the owner tests on a real iPhone: install the app, sign in with a code, get the 3:00 PM call, answer, vote, and see the decision. Delivery under Focus modes and Low Power Mode is checked then.

## Amendments

- 2026-11-22 (#335): An admin's **Sign out everywhere** no longer depends on the switch. Sessions last 90 days on every install, web app or not, so with the switch off, which is the default, a stolen signed-in laptop could be cut off only by deactivating the member. Ending sessions is a security control, not a web app feature. Sign-in codes, a member's own **Devices**, and signing out one device still need the switch.
- 2026-12-12 (#437): Guests may sign in with a code, which only an admin makes, and get pushes for invited calls only. The rule above all others: a guest never sees, or gets notified about, a call they aren't invited to. So a guest gets only a fixed list of kinds (their invitation and reminder, their roles, a change of place, the decision, and a call off), and only while invited to that call, checked when the push is queued and again before it's sent. A guest has no channel choice: without Slack, pushes only; with Slack, both. A code works only while its holder is still a guest, or still not one, as when it was made, and a change of role deletes an unused code. The assistant stays members-only.
- 2026-12-27 (#503): On an install with no sign-in provider, the web app is always on, and a new household without Slack starts with it on. See [ADR 0015](0015-optional-slack.md).
- 2026-12-27 (#507): The monthly recap pushes too, to members on **Web app** or **Both**, because a member on the web app may never read the channel. Badges and schedule changes still don't.
