# ADR 0013: Going out to eat is part of the answer, and the majority decides for the whole household

| | |
|---|---|
| Status | Accepted |
| Date | 2026-12-04 |
| Builds on | [ADR 0005](0005-deterministic-ranking-first.md) and [ADR 0007](0007-seeded-weighted-ranking.md) (Let Dinnerbell pick draws as ranking does) |
| Issue | [#57](https://github.com/dsmorgan/dinnerbell/issues/57) |

## Context

A call decides how the household eats at home: someone cooks, picks up, or orders. Households also go out, but settle that elsewhere, so history misses the meal. The owner's answers on #57 (2026-12-05, amended 2026-12-06): going out is part of your answer, an offer can be to go out, the majority decides for everyone, and places come from the catalog.

## Decision

**Going out is part of the answer, not a separate vote.** While answers are open, any member who's in can nominate a place, as they'd add a pick (FR-13), or ask with **Let Dinnerbell pick**. Once a call has a nomination, **I'll go out** joins **I can cook**, **I can pick up**, and **I'll order**. It combines with them: a cook with it on counts for going out, and still cooks if home wins. Nominating turns it on. Each member in without it gets a message, in Slack and as a push, about the first place only.

**Any restaurant can be nominated.** Lists show the active restaurants marked **Go out**, then the rest. A typed name that matches one is that restaurant; a new name needs its cuisine. Deciding on an unmarked restaurant marks it. **Let Dinnerbell pick** draws only marked ones.

**An offer can be to go out.** While the call takes answers, it becomes a nomination. Posted before the call opens, for a time after, it replaces the call as a cooking offer does (FR-5). Otherwise it stands alone, with seats, and is logged as eaten out.

**The majority decides, all or nothing.** When answers close, maybes turn out first. Members in on time count: with **I'll go out** for going out, without it for home. Guests and late joiners count toward the head count only. More out: the whole household goes out. More home: the call goes on as usual, and the nominations drop.

**A tie goes to the coordinator.** The coordinator, picked at random first if needed (FR-10), or any admin chooses within the role-choice wait (**Admin** > **Ranking**, never past the meal or decision time). If nobody chooses, the household goes out.

**Places are chosen as picks are.** They are the nominated places that still fit everyone, plus, with Let Dinnerbell pick, a draw ranked as ADR 0007 ranks. One place is decided at once. More go to the usual vote, among places only. Vetoes and dietary needs filter nominations as they do picks (FR-29), and again when answers close.

**Going out is a fulfillment mode.** `dine_in`, shown as **Go out**, joins `cook`, `pickup`, and `delivery`. It has no cook, pickup, or order roles; the coordinator owns the time, the reservation, and who drives. History logs it as eaten out at that place, and contributions and feedback work as for any meal. A new place joins the catalog when it's decided. Every slot offers it, but it's never one of the Schedule page's usual ways, which only nudge home picks.

## Defaults chosen

The owner left these open. Each follows what suggestions, offers, and added picks do.

- **Nominations belong to the call.** They stay across a re-run, a call-off, and a restart, as answers do. A re-run clears the count.
- **A nomination counts only while its nominator is in.** Out or Maybe takes it out of play; being in again brings it back.
- **You take back only your own nomination**, while answers are open.
- **Nominating needs In first**; an offer counts you in. Guests can't nominate, and don't get I'll go out.
- **Once per place**, and one Let Dinnerbell pick per call.
- **Limits.** At most 3 places a member, and 10 a call.
- **Offers while voting.** An offer to go out joins a going-out vote as a place. During a tie or a vote on home it's refused, because the household decides together. An offer to eat at home stands alone while the call is going out or tied, and going out drops home picks from earlier offers.
- **Nothing to choose.** A tie with nothing that fits at home goes out. Going out with no place that fits everyone stays in: members who'd go out get a message, and the call says why.
- **A settled tie still votes.** The vote gets at least 15 minutes after the tie settles, never past the meal time or 23:59.
- **Answers.** In and Maybe keep I'll go out; Out drops it. When the last live nomination goes, it turns off for everyone, with a message. The next one in play, new or back, counts as the first, so people hear again. A settled tie can't be chosen again.
- **While tied**, everything about the picks waits for the choice. Only the coordinator gets the tie message; admins see it on the call's page.
- **The coordinator hears once**, in the decision's post and push, with no assignment message. One picked at a tie hears both in one message.
- **During a going-out vote**, members add only places, and shuffle is off.
- **The decision is fixed.** Assign roles and Change the place refuse it; re-run the call to choose again. The time and hand-off still change. After Mark done, an admin corrects it only to a home way.
- **Let Dinnerbell pick** draws the household's usual number of places.
- **The assistant** doesn't nominate, turn on I'll go out, or offer to go out yet.

## Consequences

- One answer carries both questions, so there's no new window.
- The `event`, `proposal`, and `feedback` mode checks change, so migration 0049 rebuilds those tables.
- Slack and the web offer the same choices.
