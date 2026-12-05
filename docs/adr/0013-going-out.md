# ADR 0013: Going out to eat is part of the answer, and the majority decides for the whole household

| | |
|---|---|
| Status | Accepted |
| Date | 2026-12-04 |
| Builds on | [ADR 0005](0005-deterministic-ranking-first.md) and [ADR 0007](0007-seeded-weighted-ranking.md) (Let Dinnerbell pick draws as ranking does) |
| Issue | [#57](https://github.com/dsmorgan/dinnerbell/issues/57) |

## Context

A call decides how the household eats at home: someone cooks, picks up, or orders. Households also go out to eat, and settle that outside Dinnerbell, so history and contributions miss the meal. The owner answered the open questions on #57 on 2026-12-05: going out is part of the same answer as in or out, the majority decides for everyone, and a place is chosen as picks are.

## Decision

**Going out is part of the answer, not a separate vote.** While answers are open, any member who's in can nominate a place to go out to: a catalog restaurant marked `dine_in`, a place by name with its cuisine, or **Let Dinnerbell pick**. Nominating works like adding a pick (FR-13) and answers the nominator **Go out**. Once a call has a nomination, **In** splits into **In, at home** and **Go out**. Each member who answered In at home before a nomination gets one message about it, through the outbox, so Slack and web push both carry it.

**The majority decides, all or nothing.** When answers close, maybes turn out first. Members who are in on time count: In at home against Go out. Guests and late joiners count toward the head count only. Fewer than two in ends the call as today. More Go out answers: the whole household goes out. More at home: the call goes on as today, and the nominations drop.

**A tie goes to the coordinator.** The coordinator, picked at random first if needed (FR-10), or any admin chooses within the role-choice wait (**Admin** > **Ranking**, never past the meal or decision time). If nobody chooses, the household goes out. The choice is audited and logged.

**Places are chosen as picks are.** The places are the nominated places that still fit everyone, plus, if anyone chose Let Dinnerbell pick, dine-in restaurants ranked as a pickup draw is (the same filters, ADR 0007). One place in all is decided at once. More than one goes to the usual vote, among places only, with FR-16's tie rules. Vetoes and dietary needs filter nominations as they do picks (FR-29), and again when answers close.

**Going out is a fulfillment mode.** `dine_in` joins `cook`, `pickup`, and `delivery`. It has no cook, pickup, or order roles; the coordinator owns the time, the reservation, and who drives. History logs it as eaten out at that place, coordinating counts toward contributions as now, and feedback works as for any meal. A place by name becomes a restaurant catalog item with `dine_in` when it's decided. Every meal slot offers it.

## Defaults chosen

The owner's decisions left these open. Each follows suggestions and added picks.

- **Nominations belong to the call.** They stay across a re-run, a call-off, and a restart, as answers and suggestions do. A re-run clears the count and the tie.
- **A nomination counts only while its nominator is in.** Answering Out or Maybe takes it out of play; answering In again brings it back, as an offer's pick does.
- **Only your own.** You take back only your own nomination, while answers are open.
- **Nominating needs In first.** Guests can't nominate or answer Go out.
- **Once per place.** A second nomination of a place is refused with "Answer Go out instead." One Let Dinnerbell pick per call.
- **Limits.** Each member nominates at most 3 places; a call holds at most 10, the size of a vote.
- **A name the catalog has as a dine-in restaurant is that restaurant.** A name the catalog has without dine-in stays a name, and the restaurant gains `dine_in` when it's decided.
- **Going out drops offers' home picks**, audited as `event.pick_dropped`. While a call is going out or tied, a new offer stands on its own. An offer is never dine-in.
- **Nothing to choose.** A tie with nothing that fits at home goes out. Going out with no place that fits everyone stays in: members who answered Go out get a message, and the call shows why. After a tie, Go out is refused then, and the wait running out stays in.
- **A settled tie still votes.** The vote gets at least 15 minutes after the tie settles, never past the meal time or 23:59, audited as FR-61's move.
- **Answers.** A plain In keeps Go out. When the last live nomination goes, every Go out turns back to at home, with a message, so the next nomination tells them again. A settled tie can't be chosen again.
- **While tied**, voting, adding, locking, shuffling, setting the way, and Decide now wait for the choice. Only the coordinator gets the tie message; admins see it on the call's page.
- **During a going-out vote**, members add only dine-in places, and shuffle is off.
- **The decision is fixed.** Assign roles and Change the place refuse a decision to go out; re-run the call to choose again. The meal time and the hand-off still change. After Mark done, an admin corrects the place only to a home way.
- **Let Dinnerbell pick** draws the household's usual number of places, leaving out nominated ones.
- **The assistant** doesn't nominate or answer Go out yet.

## Consequences

- One answer carries both questions, so the count needs no new window.
- Going out records the meal, so variety, history, and contributions stay whole.
- The `event`, `proposal`, and `feedback` mode checks change, so migration 0049 rebuilds those tables with foreign keys off.
- Slack carries the new answer, nominations, and the tie choice on the Your answer card, the reminder, and the Home tab, so Slack and the web offer the same choices.
