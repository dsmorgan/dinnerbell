# Architecture decision records

Each ADR records one decision and the reasoning behind it, in under about 1,000 words. Design detail belongs in the [spec](../spec.md), not in ADRs.

| ADR | Decision | Status |
|---|---|---|
| [0001](0001-slack-first-channel.md) | Slack is the first channel, behind a channel adapter | Accepted, amended by 0015 |
| [0002](0002-oidc-sign-in.md) | Generic OpenID Connect sign-in with Slack as the configured provider | Accepted, amended by 0015 |
| [0003](0003-agpl-license.md) | AGPL-3.0 license | Accepted |
| [0004](0004-stack.md) | Python, FastAPI, HTMX, SQLite, one container | Accepted |
| [0005](0005-deterministic-ranking-first.md) | Deterministic, explainable ranking before any LLM | Accepted, amended by 0007 |
| [0006](0006-test-instance.md) | Test in a second instance of the same image, not a second channel | Accepted |
| [0007](0007-seeded-weighted-ranking.md) | Seeded, weighted random ranking among places that pass every filter | Accepted |
| [0008](0008-feedback-informed-ranking.md) | Ratings move the rater's own score, and the household sees a hint | Accepted |
| [0009](0009-optional-assistant.md) | An optional assistant drafts through the domain API, and a member confirms | Accepted, amended by 0012 |
| [0010](0010-optional-web-app.md) | An optional web app with push notifications, beside Slack | Accepted, amended by 0015 |
| [0011](0011-local-weather.md) | Local weather for Dinnerbone's Den, from Open-Meteo, only if an admin turns it on | Accepted, extended by 0014 |
| [0012](0012-assistant-memory.md) | The assistant keeps a short, shared memory of each member's tastes, filled in the background | Accepted |
| [0013](0013-going-out.md) | Going out to eat is part of the answer, and the majority decides for the whole household | Accepted |
| [0014](0014-assistant-weather.md) | The assistant reads the local weather Dinnerbell already has, with a forecast from the same request | Accepted |
| [0015](0015-optional-slack.md) | Slack is optional, and the web app can carry everything | Accepted |
