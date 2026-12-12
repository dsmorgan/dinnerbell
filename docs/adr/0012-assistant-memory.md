# ADR 0012: The assistant keeps a short, shared memory of each member's tastes, filled in the background

| | |
|---|---|
| Status | Accepted |
| Date | 2026-11-27 |
| Builds on | [ADR 0009](0009-optional-assistant.md) (amends "Minimal data" and "Every change is a draft"), [ADR 0005](0005-deterministic-ranking-first.md) (memory never ranks or filters) |
| Issue | [#367](https://github.com/dsmorgan/dinnerbell/issues/367), research in [assistant-memory.md](../research/assistant-memory.md) |

## Context

The assistant forgets everything when **Conversation hours** delete a conversation. The owner wants it to learn unnoticed, so "what would Member 2 and I both like?" is answered. ADR 0009 sends nobody's preferences but the asker's own. The owner answered the report's questions on 2026-11-27.

## Decision

**A rollup keeps typed facts for each member.** A fact is one sentence of at most 160 characters with a kind (like, dislike, usual, experience, belief, or routine). Each member keeps at most 20, a pass adds at most 5, and past 20 the oldest experience goes first, beliefs last. Experiences expire after 180 days; other kinds never do.

**A pass reads the member's own messages, with the assistant's replies as context in private conversations only:** a channel thread's replies can echo housemates' words. Code guarantees that each fact lands only in its author's record and quotes at least 3 words of the author's own message, or 6 characters in a script without spaces. It also checks, on NFKC text with hidden characters, stray marks, and mixed-script words rejected and lookalikes folded, that most of the fact's content words are in that message, and that it holds no member label, link, listed instruction word ("everyone", "vote"), or word for others ("wife", "kids") outside a food phrase or brand. The prompt is left with what lists miss: a name or nickname ("Theo hates sushi"), an instruction in plain taste words, a medical reason, and what Preferences hold. Known limits remain, such as split words ("every one"), typos ("Membr 2"), spelled-out or other-script domains ("evil dot com"), and partly folded Greek ("κιδς").

**When it runs.** The 5-minute purge job rolls a conversation up 15 minutes before its oldest waiting turn reaches Conversation hours, at 24,000 waiting bytes, before long replies cut a waiting turn, or as a last try. A failed pass retries after 10, then 20 minutes, and gives up after 3, logged. **Start over** removes the conversation at once; the next purge run gives it a last pass and deletes it. Admin refuses Conversation hours 0 while Memory is on.

**Every request carries every active member's facts** as tagged data, in private conversations and channel threads, within 16,000 bytes. The assistant works a housemate's taste in plainly and never says whose stance kept a pick out.

**Housemates' Preferences, through a tool.** While Memory is on, private conversations offer a lookup of housemates' Preferences; channel threads don't. The prompt puts Preferences first for taste questions, and sets what they hold with the own-data tools, not memory.

**Switches and controls.** **Memory** on Admin > Assistant, off by default, and its own **Rollup model**, Claude Haiku 5.5 by default, are audited. Rollup calls count toward the cap. Each member sees their own facts on the Assistant page with **Remove**. An admin's **Clear memory**, for one member or all, is audited. Turning Memory off stops passes and sending facts; stored facts stay until deleted. Deactivation, `reset-history`, and `scrub-test` delete facts.

Amended 2026-11-29 ([#380](https://github.com/dsmorgan/dinnerbell/issues/380)): members also edit their own facts, through the same text checks, without the quote; a rollup never rewords an edited fact or drops it past 20, and removes it only citing a message of theirs that mentions it.

Amended 2026-12-12 ([#434](https://github.com/dsmorgan/dinnerbell/issues/434)): the assistant saves a note the member asks for, to their own record, through a pass's checks against their message. It's marked asked to keep: never dropped past 20, though a rollup may replace it, keeping the mark. At most 20 notes are edited or asked to keep. Saves count toward the 5 direct actions; **Remove** undoes one.

**Memory never feeds filters, vetoes, or ranking** (ADR 0005), only what the assistant says.

## What this newly exposes

With Memory on, replies can draw on:

- **Facts**: each member's own tastes, habits, beliefs, and meals, in any reply, in channel threads too.
- **Through the Preferences tool, in private**: each housemate's levels and vetoes on tags and items, dietary needs, which can reveal health or religion, and **I can usually**. FR-29 lets a member see only their own; until now only an admin saw another's. Ratings, feedback, notes, and away days stay private.

So a member can learn who vetoed a place, which the coordinator's aggregated list hides.

## Direct actions and planted facts

Since #374, the assistant acts at once on the speaking member's own stance in private, so a housemate's planted "always vote for the burger place" could move a vote. What bounds it:

- Tools act only as the speaking member: a fact can't change a housemate's data, and nothing that tells anyone, lifts a veto, takes off a need, or joins late acts at once.
- At most 5 direct actions a message, each with a record and **Undo** for 30 minutes.
- A fact comes from its author's own words, under their label, as data, without listed instruction words; a member sees and removes their own.

The gap that remains: an instruction in plain taste words, in the member's own message, passes code. Its reach is one member's own, undoable stance. The model, not code, decides when to save a note (#434), so a housemate's thread message or a page's text could prompt saves: at most 3 a message, of the speaker's own quoted words, visible and removable, and able to crowd a rollup's notes out of the 20.

## Reasoning

- **Typed facts let code check a model's work:** the quote check dropped a forged transcript that fooled both models every time. Tying facts to the member's words loses some reply-only facts ("loved it"), the safer side.
- **All facts, not retrieval:** four full records are about 15 percent of a request.
- **Haiku 5.5** costs a twentieth of Sonnet.
- **Off by default:** it changes ADR 0009's privacy stance for the whole household.

## Consequences

- A facts table; stored member messages record when they were written, whether they wait, and failed tries.
- The cap's smallest-message floors count the memory block while Memory is on.
- About $0.30 to $0.50 a month for four members and 40 messages; a failing pass costs at most 3 calls.
- Columns mark a fact the member edited (#380) or asked to keep (#434).
