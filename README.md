# <img src="src/dinnerbell/web/static/logo-mark.svg" width="48" height="48" alt="" align="absmiddle"> Dinnerbell

[![CI status](https://github.com/dsmorgan/dinnerbell/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/dsmorgan/dinnerbell/actions/workflows/ci.yml?query=branch%3Amain)
[![Latest release](https://img.shields.io/github/v/release/dsmorgan/dinnerbell)](https://github.com/dsmorgan/dinnerbell/releases/latest)
[![License](https://img.shields.io/github/license/dsmorgan/dinnerbell)](LICENSE)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/dsmorgan/dinnerbell/badge)](https://scorecard.dev/viewer/?uri=github.com/dsmorgan/dinnerbell)

Dinnerbell answers three questions for your household at the same time each day: who's eating, what are we eating, and who's cooking, picking up, or ordering it.

It asks in Slack, in its own web app, or in both, ranks meals that fit everyone eating, assigns the work, and celebrates who did it with badges. It runs as one container on your own hardware, with a mobile-friendly website for the catalog, preferences, history, and stats.

With the web app, members install Dinnerbell on their phone from the browser, answer calls there, and get push notifications. Slack is optional: without it, everyone signs in with a code an admin gives them.

You need a host that runs containers and an HTTPS hostname your phones can reach.

**Status:** before 1.0, so a minor release can still change settings or behavior; its **Upgrade notes** in the [changelog](CHANGELOG.md) say what to do. [What 1.0 promises](CONTRIBUTING.md#what-10-promises) lists what stays stable from 1.0.

## How a dinner works

Dinnerbell asks early, so dinner is settled before anyone is hungry. With the default schedule, it asks at 3:00 PM for a 6:30 PM dinner. Here's a takeout night for a family of four.

```mermaid
flowchart TB
    ask["🔔 3:00 PM<br/>Who's eating tonight?<br/>in Slack and the app"]
    answer["🙋 Everyone answers<br/>Alex: in, can pick up<br/>Sam and Kim: in<br/>Jo: out"]
    suggest["🍽️ 4:30 PM<br/>Three ideas that suit<br/>the three eating:<br/>tacos, pho, or pizza"]
    vote["🗳️ Everyone votes<br/>Tacos win"]
    decide["✅ 5:15 PM<br/>Tacos at 6:30<br/>Alex picks them up"]
    eat["🌮 6:30 PM<br/>Taco night"]
    after["⭐ Afterward<br/>Rate the tacos<br/>Alex's pickup counts toward a badge"]

    subgraph row1[" "]
        direction LR
        ask --> answer --> suggest --> vote
    end
    subgraph row2[" "]
        direction LR
        decide --> eat --> after
    end
    row1 --> row2

    classDef bell fill:#2E6B6F,stroke:#1F4A4D,color:#FFFFFF
    classDef family fill:#FFF3E0,stroke:#C27A34,color:#2A1810
    classDef meal fill:#E0994C,stroke:#B9712F,color:#2A1810
    class ask,suggest,decide bell
    class answer,vote,after family
    class eat meal
    style row1 fill:none,stroke:none
    style row2 fill:none,stroke:none
```

1. **Dinnerbell asks.** At 3:00 PM, it posts in your family's Slack channel, pushes to phones with the web app, or both: who's eating tonight?
2. **Everyone answers,** in Slack or the web app. Tap **In**, **Maybe**, or **Out**, and say whether you can cook, pick up, or order. Dinnerbell reminds anyone who forgets. Going away? Tap **Away until…**, and calls until you're back answer you Out.
3. **Dinnerbell suggests three meals** from your family's list. It skips anything someone eating can't or won't eat, favors what people like, and mixes things up from day to day.
4. **Everyone votes, and dinner is set.** Dinnerbell posts the plan and messages whoever is cooking, picking up, or ordering.
5. **After dinner,** someone taps **Mark done**, or Dinnerbell does it two hours later. Rate the meal if you like, and new badges are announced.

In the diagram, teal steps are Dinnerbell and cream steps are you. The times are the defaults; anyone can change them on the **Schedule** page.

Lunch and breakfast calls work the same way. Their daily calls are off by default, and anyone can start a call for breakfast, lunch, or dinner when they want one.

For the household, these guides explain the rest: [coordinating a meal](docs/coordinating.md), [how Dinnerbell picks meals](docs/ranking.md), [contributions and badges](docs/contributions.md), and [members and guests](docs/members.md).

## How it runs

Without Slack, the Slack parts of this diagram go away, and everything reaches phones through your proxy and the push services.

```mermaid
flowchart LR
    subgraph phones["Household phones"]
        slackapp["Slack app"]
        browser["Browser, or the<br/>installed web app"]
    end

    slack["Slack"]
    push["Push services<br/>Apple, Google,<br/>Mozilla, Microsoft"]
    proxy["Reverse proxy or tunnel<br/>TLS on your hostname"]

    subgraph host["Your container host"]
        app["Dinnerbell container<br/>port 8013"]
        db[("SQLite in the<br/>data volume")]
    end

    slackapp <--> slack
    app <-->|"Socket Mode WebSocket,<br/>opened by Dinnerbell"| slack
    browser -->|"HTTPS"| proxy
    browser -.->|"Sign in with Slack"| slack
    proxy --> app
    app -.->|"Web push, while<br/>the web app is on"| push
    push -.-> browser
    app --> db

    classDef device fill:#FFF3E0,stroke:#C27A34,color:#2A1810
    classDef slackc fill:#611F69,stroke:#3F0E40,color:#FFFFFF
    classDef proxyc fill:#E0994C,stroke:#B9712F,color:#2A1810
    classDef appc fill:#2E6B6F,stroke:#1F4A4D,color:#FFFFFF
    classDef dbc fill:#FBE8CC,stroke:#2E6B6F,color:#2A1810
    classDef ext fill:#FFFFFF,stroke:#8A7F72,color:#2A1810
    class slackapp,browser device
    class slack slackc
    class push ext
    class proxy proxyc
    class app appc
    class db dbc
    style phones fill:#FDF6EC,stroke:#C27A34,color:#2A1810
    style host fill:#EAF3F3,stroke:#2E6B6F,color:#2A1810
```

Dinnerbell opens every outside connection: to Slack and your sign-in provider, if you use them; to the push services while the web app is on; to Open-Meteo when you turn on local weather; and to Anthropic and the menu pages members give it when you turn on the assistant. The only inbound traffic is HTTPS from phones, through your proxy or tunnel, including the return from a sign-in provider.

## What you need

| Piece | Why | Alternatives |
|---|---|---|
| A Linux host (64-bit x86) that runs containers, always on | Runs one container and its data volume | podman with podman-compose 1.0.6 or later, or Docker with the compose plugin |
| Optional: a Slack workspace where you can create apps | Dinnerbell posts calls in a Slack channel, and signs people in with Slack | A new workspace for the household, on the free plan, or [no Slack](docs/setup.md#set-up-without-slack) and the web app alone |
| An HTTPS hostname that phones can reach | The website, and the web app's push notifications, need HTTPS, as does the redirect back from Sign in with Slack | Any reverse proxy or tunnel with TLS: Pangolin, Cloudflare Tunnel, Tailscale Funnel, or Caddy or Traefik on a public IP |
| A phone or computer for each adult | Members answer calls and get reminders | The [web app](docs/members.md#the-web-app) with push notifications, Slack, or both. People sign in with a one-time code, with Slack, or with [another OpenID Connect provider](docs/setup.md#use-a-different-sign-in-provider), such as Google |

You don't need a calendar or an email server. The [assistant](docs/configuration.md#the-assistant) is optional and needs an Anthropic API key. One install serves one household of a handful of adults. Dinnerbell backs up its database every night inside its data volume; you copy the backups off the host.

## Run it

Each release is a prebuilt, attested image on GitHub Container Registry. Start with the [quick install](docs/install.md), or the [setup guide](docs/setup.md) to install from a git clone. Both cover installing with and without Slack. Then see [Back up and upgrade](docs/backup-and-upgrade.md), the [configuration reference](docs/configuration.md), and [CHANGELOG.md](CHANGELOG.md).

<img src="src/dinnerbell/web/static/logo-test-mark.svg" width="24" height="24" alt="" align="absmiddle"> A [test instance](docs/test-instance.md) shows Dinnerbot, a half-built blueprint of Dinnerbone the hamster, so you can tell it from production at a glance.

## Why

Four adults, four schedules, one kitchen. The daily "what are we eating?" lands at the moment of hunger, takes too long, converges on the same cuisines, and lands on the same person. Dinnerbell moves the question earlier, makes the choice fit the people eating, and makes the decision stick.

## Stack

Python, FastAPI, HTMX, SQLite, optional Slack Bolt in Socket Mode, one container. See [ADR 0004](docs/adr/0004-stack.md). The [spec](docs/spec.md) and the [decision records](docs/adr/) explain the design.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Commits need a DCO sign-off.

## License

[AGPL-3.0-or-later](LICENSE). See [ADR 0003](docs/adr/0003-agpl-license.md) for why. The Figtree font in `src/dinnerbell/web/static/fonts/` is under the [SIL Open Font License 1.1](src/dinnerbell/web/static/fonts/Figtree-OFL-1.1.txt).
