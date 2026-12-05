# SPDX-License-Identifier: AGPL-3.0-or-later
"""Ranking (spec section 7, ADR 0005, ADR 0007): worked examples, property-style checks over
hundreds of seeded random snapshots, then how often the draw picks each place over a couple of
thousand seeds. No database."""

from __future__ import annotations

import math
import random
from collections import Counter
from dataclasses import replace

import pytest

from dinnerbell.domain.catalog import DEFAULT_MEALS, MODE_ORDER, Meal, Mode
from dinnerbell.domain.events import Coverage
from dinnerbell.domain.meals import Slot
from dinnerbell.domain.ranking import (
    MODE_COMPONENTS,
    Component,
    GroupPreferences,
    Ranked,
    RankingSnapshot,
    RankItem,
    _draw,
    _exponential,
    _log_weight,
    _Scored,
    _scored,
    candidates,
    components,
    join_names,
    rank,
    ranking_seed,
    redraw,
)
from dinnerbell.domain.schedule import Weights

THAI, MEXICAN, ETHIOPIAN, VEGAN, GLUTEN_FREE = 1, 2, 3, 4, 5
NAMES = {THAI: "Thai", MEXICAN: "Mexican", ETHIOPIAN: "Ethiopian"}


def item(
    item_id: int,
    name: str,
    *modes: Mode,
    cuisine: int = THAI,
    tags: frozenset[int] = frozenset(),
    cooks: frozenset[int] = frozenset(),
    meals: frozenset[Meal] = DEFAULT_MEALS,
) -> RankItem:
    return RankItem(
        id=item_id,
        name=name,
        modes=frozenset(modes or (Mode.PICKUP,)),
        tag_ids=frozenset({cuisine}) | tags,
        cuisine_ids=frozenset({cuisine}),
        cook_ids=cooks,
        meals=meals,
    )


def snapshot(*items: RankItem, **changes: object) -> RankingSnapshot:
    base = RankingSnapshot(
        items=items,
        preferences=GroupPreferences(),
        coverage=Coverage(cooks=(1,), pickups=(1,), orderers=(1,)),
        weights=Weights(),
        window_days=7,
        meal=Meal.DINNER,
        cuisine_names=NAMES,
        member_names={1: "Alex", 2: "Sam"},
    )
    return replace(base, **changes)  # type: ignore[arg-type]


def test_hard_filters() -> None:
    siam = item(1, "Siam", Mode.PICKUP, Mode.DELIVERY)
    tacos = item(2, "Tacos", Mode.COOK, cuisine=MEXICAN, cooks=frozenset({2}))
    salad = item(3, "Salad", Mode.PICKUP, cuisine=MEXICAN, tags=frozenset({VEGAN}))
    base = snapshot(siam, tacos, salad, coverage=Coverage(cooks=(1,), pickups=(1,)))
    # Tacos: only member 2 can cook it and 2 didn't volunteer. Siam delivery: nobody orders.
    assert {(i.id, m) for i, m in candidates(base)} == {(1, Mode.PICKUP), (3, Mode.PICKUP)}
    vetoed = replace(base, preferences=GroupPreferences(vetoed_tags=frozenset({MEXICAN})))
    assert {(i.id, m) for i, m in candidates(vetoed)} == {(1, Mode.PICKUP)}
    by_item = replace(base, preferences=GroupPreferences(vetoed_items=frozenset({1})))
    assert {(i.id, m) for i, m in candidates(by_item)} == {(3, Mode.PICKUP)}
    vegan_guest = replace(base, guest_needs=frozenset({VEGAN}))
    assert {(i.id, m) for i, m in candidates(vegan_guest)} == {(3, Mode.PICKUP)}


def test_recent_items_drop_out_unless_nothing_else_fits() -> None:
    siam, tacos = item(1, "Siam"), item(2, "Taqueria", cuisine=MEXICAN)
    recent = snapshot(siam, tacos, recent_items={1: 2}, last_eaten_days={1: 2})
    assert [r.item_id for r in rank(recent)] == [2]
    only = snapshot(siam, recent_items={1: 2}, last_eaten_days={1: 2})
    assert [r.item_id for r in rank(only)] == [1]


def test_scores_follow_the_spec_table() -> None:
    cook = item(1, "Pad Thai", Mode.COOK, cooks=frozenset({1}))
    snap = snapshot(
        cook,
        preferences=GroupPreferences(item_scores={1: 2}, tag_scores={THAI: 3}),
        recent_cuisines={THAI: 2},
        suggesters={1: ("Alex", "Sam")},
        default_modes=frozenset({Mode.COOK}),
    )
    (top,) = rank(snap)
    assert top.components == {
        Component.SOFT_PREFERENCE: 2 + 0.5 * 3,
        Component.CUISINE_VARIETY: -(1 - 2 / 7) * 3.0,
        Component.NOVELTY: 1.0,
        Component.SUGGESTED: 2 * 2.0,
        Component.DEFAULT_MODE: 0.5,
        Component.VOLUNTEER_FIT: 0.5,
    }
    assert top.score == round(sum(top.components.values()), 6)
    # The two biggest positives, then every penalty.
    assert top.reasons == ("Suggested by Alex and Sam.", "A favorite with tonight's group.", "Had Thai 2 days ago.")


def test_weights_scale_components() -> None:
    snap = snapshot(
        item(1, "Siam"), weights=Weights(novelty=0.0, default_mode=4.0), default_modes=frozenset({Mode.PICKUP})
    )
    (top,) = rank(snap)
    assert top.components[Component.NOVELTY] == 0.0
    assert top.components[Component.DEFAULT_MODE] == 2.0
    assert top.reasons == ("Pickup is a usual choice.",)


def test_reasons_cover_every_component() -> None:
    cook = item(1, "Curry", Mode.COOK, cooks=frozenset({1, 2}))
    snap = snapshot(
        cook,
        coverage=Coverage(cooks=(1, 2)),
        weights=Weights(soft_preference=0, cuisine_variety=0, novelty=0, suggested=0, default_mode=0),
        last_eaten_days={1: 30},
    )
    assert rank(snap)[0].reasons == ("Alex and Sam offered to cook and knows this one.",)
    novel = snapshot(item(1, "New"), weights=Weights(default_mode=0))
    assert rank(novel)[0].reasons == ("New to the household.",)
    plain = snapshot(item(1, "Old"), last_eaten_days={1: 40})
    assert rank(plain)[0].reasons == ("Works for everyone who's in.",)
    disliked = snapshot(item(1, "Meh"), last_eaten_days={1: 40}, preferences=GroupPreferences(item_scores={1: -1}))
    assert rank(disliked)[0].reasons == ("Not everyone's favorite.",)
    today = snapshot(item(1, "Again", cuisine=MEXICAN), last_eaten_days={1: 40}, recent_cuisines={MEXICAN: 0})
    assert rank(today)[0].reasons == ("Had Mexican today.",)
    yesterday = replace(today, recent_cuisines={MEXICAN: 1})
    assert rank(yesterday)[0].reasons == ("Had Mexican yesterday.",)


def ids(ranked: list[Ranked]) -> list[int]:
    return [r.item_id for r in ranked]


def test_temperature_zero_is_score_order_with_ties_drawn_at_random() -> None:
    """T = 0: a better score always comes first. Equal scores are drawn at random, not by name
    or by when they were last eaten (#78)."""
    a, b, c, d = item(1, "Bravo"), item(2, "alpha"), item(3, "Charlie", cuisine=MEXICAN), item(4, "Delta")
    liked = GroupPreferences(item_scores={4: 2, 3: 1})
    eaten = {"last_eaten_days": {1: 20, 2: 20}, "weights": Weights(novelty=0)}  # once a tie-break
    snap = snapshot(a, b, c, d, preferences=liked, limit=4, temperature=0.0, **eaten)
    for seed in range(50):
        ranked = rank(replace(snap, seed=seed))
        assert ids(ranked)[:2] == [4, 3] and set(ids(ranked)[2:]) == {1, 2}
        assert [r.score for r in ranked] == sorted((r.score for r in ranked), reverse=True)
    firsts = Counter(ids(rank(replace(snap, preferences=GroupPreferences(), seed=seed)))[0] for seed in range(80))
    assert set(firsts) == {1, 2, 3, 4}  # every one of the equals gets a turn
    assert len(rank(replace(snap, limit=2))) == 2
    assert rank(replace(snap, limit=0)) == []


def test_the_same_seed_gives_the_same_picks_and_a_new_run_draws_again() -> None:
    places = [item(n, f"Place {n}", cuisine=n) for n in range(1, 11)]
    snap = snapshot(*places, seed=ranking_seed(1, 7, 1))
    assert rank(snap) == rank(snap) == rank(replace(snap, items=tuple(reversed(places))))
    runs = {tuple(ids(rank(replace(snap, seed=ranking_seed(1, 7, run))))) for run in range(1, 11)}
    assert len(runs) > 1


def test_the_seed_is_a_stable_digest_of_the_call_and_run() -> None:
    """Not ``hash()``, which changes from one process to the next, so a restarted app ranks a
    call the same way."""
    assert ranking_seed(1, 7, 1) == ranking_seed(1, 7, 1) == 0x606586BC869DF272
    assert len({ranking_seed(1, 7, 1), ranking_seed(1, 7, 2), ranking_seed(1, 8, 1), ranking_seed(2, 7, 1)}) == 4


def test_equals_counts_the_candidates_with_the_same_score() -> None:
    places = [item(n, f"Place {n}", cuisine=n) for n in range(1, 5)]
    ranked = rank(snapshot(*places, preferences=GroupPreferences(item_scores={4: 1}), limit=4, temperature=0.0))
    assert [(r.item_id == 4, r.equals) for r in ranked] == [(True, 1), (False, 3), (False, 3), (False, 3)]


def test_suggestions_always_make_the_vote() -> None:
    """A suggestion is an explicit request: it's in whenever it passes the hard filters, ahead
    of the draw, however it scores. With more than ``limit - 1`` of them, the best of them fill
    ``limit - 1`` places and the rest compete in the draw."""
    places = [item(n, f"Place {n}", cuisine=n) for n in range(1, 9)]
    scores = GroupPreferences(item_scores={1: -6, 2: 3, 3: 3, 4: 3})
    snap = snapshot(*places, preferences=scores, suggesters={1: ("Alex",)})
    for seed in range(100):
        assert ids(rank(replace(snap, seed=seed)))[0] == 1
    vetoed = replace(snap, preferences=replace(scores, vetoed_items=frozenset({1})))
    assert all(1 not in ids(rank(replace(vetoed, seed=seed))) for seed in range(20))
    many = replace(snap, suggesters=dict.fromkeys((1, 2, 3, 5, 6), ("Alex",)), limit=3)
    for seed in range(50):
        picked = ids(rank(replace(many, seed=seed)))
        assert sorted(picked[:2]) == [2, 3]  # the two best suggestions
        assert picked[2] not in {2, 3}  # the third place is a draw, not a guaranteed suggestion


def test_suggestions_cant_fill_the_whole_vote() -> None:
    """Step 5: at most ``limit - 1`` guaranteed suggestion places, so one member's three
    suggestions don't fill a vote of 3 with no draw. At temperature 0 the draw takes the best
    score, here a place nobody suggested, so the third place shows the cap."""
    places = [item(n, f"Place {n}", cuisine=n) for n in range(1, 8)]
    snap = snapshot(
        *places,
        preferences=GroupPreferences(item_scores={7: 6}),  # 7 scores 7; each suggested place scores 3
        suggesters=dict.fromkeys((1, 2, 3), ("Alex",)),
        temperature=0.0,
    )
    for seed in range(30):
        picked = ids(rank(replace(snap, seed=seed)))
        assert len(picked) == 3 and set(picked[:2]) <= {1, 2, 3}
        assert picked[2] == 7  # drawn: the best score left, though the third suggestion fits
    firsts = {tuple(ids(rank(replace(snap, seed=seed)))[:2]) for seed in range(30)}
    assert len(firsts) > 1  # the tied suggestions that make the cap are chosen at random
    # The cap is limit - 1, whatever the limit: 1 for a vote of 2, none for a vote of 1.
    assert sum(1 in ids(rank(replace(snap, limit=2, seed=seed))) for seed in range(30)) < 30
    for seed in range(30):
        two = ids(rank(replace(snap, limit=2, seed=seed)))
        assert two[0] in {1, 2, 3} and two[1] == 7
        assert ids(rank(replace(snap, limit=1, seed=seed))) == [7]
    # Fewer suggestions than the cap are all in, and a candidate set too small to draw from is
    # still filled: the last place is drawn when there's anything left to draw.
    few = replace(snap, suggesters={1: ("Alex",)})
    assert all(ids(rank(replace(few, seed=seed)))[:2] == [1, 7] for seed in range(10))
    only = snapshot(places[0], places[1], suggesters=dict.fromkeys((1, 2), ("Alex",)), limit=3)
    assert sorted(ids(rank(only))) == [1, 2]


def test_the_suggestion_cap_spans_the_meal_and_the_top_up() -> None:
    """Both groups share the ``limit - 1`` guaranteed places: two suggested places for the meal
    leave none for a suggestion in the top-up, which is drawn like the rest of it."""
    lunch = frozenset({Meal.LUNCH})
    dinner_a, dinner_b = item(1, "Dinner A", cuisine=1), item(2, "Dinner B", cuisine=2)
    other_suggested = item(3, "Lunch suggested", cuisine=3, meals=lunch)
    other_favorite = item(4, "Lunch favorite", cuisine=4, meals=lunch)
    snap = snapshot(
        dinner_a,
        dinner_b,
        other_suggested,
        other_favorite,
        preferences=GroupPreferences(item_scores={4: 6}),
        suggesters=dict.fromkeys((1, 2, 3), ("Alex",)),
        temperature=0.0,
    )
    for seed in range(20):
        ranked = rank(replace(snap, seed=seed))
        assert sorted(ids(ranked)[:2]) == [1, 2] and ids(ranked)[2] == 4
        assert [r.for_meal for r in ranked] == [True, True, False]
    # With one suggestion for the meal, the other guaranteed place is the top-up's.
    one = replace(snap, suggesters={1: ("Alex",), 3: ("Alex",)})
    for seed in range(20):
        assert ids(rank(replace(one, seed=seed))) == [1, 2, 3] or ids(rank(replace(one, seed=seed))) == [1, 2, 4]
    assert all(ids(rank(replace(one, seed=seed)))[0] == 1 for seed in range(20))


def test_the_exponential_draw_is_the_one_python_makes() -> None:
    """Seed stability (#85): ``-log(1 - random())`` is what ``expovariate(1)`` computes, built on
    ``random()``, whose output Python guarantees for a seed. These values pin it."""
    pinned = {
        0: 1.8606071110652234,
        1: 0.1442910641095092,
        42: 1.020060287274801,
        2**64 - 1: 0.022067399266534695,
    }
    for seed, expected in pinned.items():
        assert _exponential(random.Random(seed)) == expected  # noqa: S311 - reproducible test data
        assert random.Random(seed).expovariate(1.0) == expected  # noqa: S311


def test_a_place_with_no_weight_is_never_drawn_over_one_with_weight() -> None:
    """At temperature 0 a worse score has log weight -inf. Its key was +inf when the exponential
    came out exactly 0 (about 2**-53); skipping such places keeps it out."""
    assert _log_weight(1.0, 2.0, 0.0) == -math.inf
    places = [item(1, "Worse", cuisine=1), item(2, "Best", cuisine=2)]  # the worse one is tried first
    snap = snapshot(*places, preferences=GroupPreferences(item_scores={2: 1}), limit=1, temperature=0.0)

    class Zero(random.Random):
        """``random()`` is 0.0, so every exponential is exactly 0 and every key would be +inf."""

        def random(self) -> float:
            return 0.0

    picks: list[_Scored] = []
    _draw(_scored(snap, for_meal=True), picks, 1, 0.0, Zero())
    assert [ranked.item_id for _, ranked in picks] == [2]


def test_each_item_is_proposed_once_in_its_best_mode() -> None:
    """#77: one pick per place. The mode with the better mode components wins; a tie goes to
    ``MODE_ORDER``."""
    siam = item(1, "Siam", Mode.DELIVERY, Mode.PICKUP)
    assert [(r.item_id, r.mode) for r in rank(snapshot(siam))] == [(1, Mode.PICKUP)]
    usual = snapshot(siam, default_modes=frozenset({Mode.DELIVERY}))
    assert [(r.item_id, r.mode) for r in rank(usual)] == [(1, Mode.DELIVERY)]
    nobody_drives = snapshot(siam, coverage=Coverage(orderers=(1,)))
    assert [(r.item_id, r.mode) for r in rank(nobody_drives)] == [(1, Mode.DELIVERY)]


def test_places_that_allow_pickup_and_delivery_give_three_different_picks() -> None:
    """#77's report: every restaurant allows both, and both are covered."""
    places = [item(n, f"Place {n}", Mode.PICKUP, Mode.DELIVERY) for n in range(1, 6)]
    ranked = rank(snapshot(*places, default_modes=frozenset({Mode.PICKUP})))
    assert len(set(ids(ranked))) == 3 and {r.mode for r in ranked} == {Mode.PICKUP}


def test_taken_items_are_left_out_and_the_limit_still_filled() -> None:
    """#77: an offer's pick doesn't shrink the ranked picks."""
    places = [item(n, f"Place {n}", Mode.PICKUP, Mode.DELIVERY) for n in range(1, 6)]
    ranked = rank(snapshot(*places, taken=frozenset({1, 3})))
    assert sorted(ids(ranked)) == [2, 4, 5]
    assert rank(snapshot(*places[:2], taken=frozenset({1, 2}))) == []


DINNER_ONLY = frozenset({Meal.DINNER})


def test_a_lunch_call_never_proposes_a_dinner_place_while_enough_lunch_places_fit() -> None:
    """#72: the meal is a hard filter. A dinner-only place, however well it scores, stays out
    while ``limit`` places for lunch pass every other filter."""
    steakhouse = item(1, "Steakhouse", meals=DINNER_ONLY)
    lunch = [item(n, f"Lunch {n}") for n in range(2, 5)]
    favored = GroupPreferences(item_scores={1: 2})
    snap = snapshot(steakhouse, *lunch, meal=Meal.LUNCH, preferences=favored, suggesters={1: ("Alex",)})
    ranked = rank(snap)
    assert sorted(ids(ranked)) == [2, 3, 4]
    assert all(r.for_meal for r in ranked)
    assert {i.id for i, _ in candidates(snap)} == {2, 3, 4}
    assert {i.id for i, _ in candidates(snap, for_meal=False)} == {1}
    # For dinner it's in, and it wins.
    assert rank(replace(snap, meal=Meal.DINNER))[0].item_id == 1


def test_a_top_up_fills_the_rest_and_ranks_after_the_meals_own_picks() -> None:
    """Too few lunch places fit, so the best of the rest fill the vote, after every lunch pick
    whatever their scores, each saying what it's usually for."""
    bagels = item(1, "Bagels", meals=frozenset({Meal.BREAKFAST}))
    steakhouse = item(2, "Steakhouse", meals=DINNER_ONLY)
    diner = item(3, "Diner", meals=frozenset({Meal.BREAKFAST, Meal.DINNER}))
    deli = item(4, "Deli", meals=frozenset({Meal.LUNCH}))
    favored = GroupPreferences(item_scores={2: 2, 3: 1})
    snap = snapshot(
        bagels, steakhouse, diner, deli, meal=Meal.LUNCH, preferences=favored, last_eaten_days={4: 30}, temperature=0
    )
    ranked = rank(snap)
    assert [(r.item_id, r.for_meal) for r in ranked] == [(4, True), (2, False), (3, False)]
    assert ranked[0].score < ranked[1].score  # the lunch place first anyway
    assert ranked[1].reasons == ("Usually for dinner.", "A favorite with tonight's group.", "New to the household.")
    assert ranked[2].reasons[0] == "Usually for breakfast and dinner."
    assert [r.item_id for r in rank(replace(snap, limit=5))] == [4, 2, 3, 1]
    # Nothing fits lunch: the vote is all top-ups.
    assert [r.item_id for r in rank(replace(snap, items=(bagels, steakhouse)))] == [2, 1]


def test_a_breakfast_call_proposes_breakfast_places_then_tops_up() -> None:
    """#58: a breakfast call's meal is breakfast. Places for breakfast come first, however well
    the others score, and with too few, places for other meals fill the vote after them."""
    bagels = item(1, "Bagels", meals=frozenset({Meal.BREAKFAST}))
    diner = item(2, "Diner", cuisine=MEXICAN, meals=frozenset({Meal.BREAKFAST, Meal.LUNCH, Meal.DINNER}))
    steakhouse = item(3, "Steakhouse", meals=DINNER_ONLY)
    deli = item(4, "Deli", cuisine=ETHIOPIAN, meals=frozenset({Meal.LUNCH}))
    favored = GroupPreferences(item_scores={3: 2, 4: 2})
    snap = snapshot(bagels, diner, steakhouse, deli, meal=Slot.BREAKFAST.meal, preferences=favored)
    ranked = rank(snap)
    assert sorted(ids(ranked[:2])) == [1, 2] and all(r.for_meal for r in ranked[:2])
    assert ranked[2].item_id in {3, 4} and not ranked[2].for_meal
    assert ranked[2].reasons[0] in {"Usually for dinner.", "Usually for lunch."}
    assert {i.id for i, _ in candidates(snap)} == {1, 2}
    # Enough breakfast places: no top-up.
    more = (bagels, diner, item(5, "Cafe", cuisine=ETHIOPIAN, meals=frozenset({Meal.BREAKFAST})), steakhouse)
    assert sorted(ids(rank(replace(snap, items=more)))) == [1, 2, 5]


def test_a_top_up_passes_every_hard_filter() -> None:
    """Vetoes, guest needs, and coverage hold for a top-up too."""
    vegan = frozenset({VEGAN})
    deli = item(1, "Deli", tags=vegan, meals=frozenset({Meal.LUNCH}))
    vetoed = item(2, "Vetoed", tags=vegan, meals=DINNER_ONLY)
    not_vegan = item(3, "Not vegan", meals=DINNER_ONLY)
    uncovered = item(4, "Uncovered", Mode.COOK, tags=vegan, cooks=frozenset({2}), meals=DINNER_ONLY)
    fresh = item(5, "Fresh", tags=vegan, meals=DINNER_ONLY)
    snap = snapshot(
        deli,
        vetoed,
        not_vegan,
        uncovered,
        fresh,
        meal=Meal.LUNCH,
        guest_needs=vegan,
        preferences=GroupPreferences(vetoed_items=frozenset({2})),
    )
    assert [(r.item_id, r.for_meal) for r in rank(snap)] == [(1, True), (5, False)]


def test_the_variety_window_applies_once_across_meals_before_the_meal_order() -> None:
    """FR-31 holds as written: a repeat only when nothing else fits, for any meal. So fresh beats
    meal fit, and meal fit beats score."""
    eaten = {"recent_items": {1: 1}, "last_eaten_days": {1: 1}}
    deli = item(1, "Deli", meals=frozenset({Meal.LUNCH}))
    dinners = [item(n, f"Dinner {n}", meals=DINNER_ONLY) for n in (2, 3, 4)]
    # Case A: the only lunch place was eaten yesterday; fresh dinner places fill the vote.
    only = snapshot(deli, *dinners, meal=Meal.LUNCH, **eaten)
    assert sorted((r.item_id, r.for_meal) for r in rank(only)) == [(2, False), (3, False), (4, False)]
    assert candidates(only) == []
    # Case B: two fresh lunch places and the recent one: the fresh two, then a dinner top-up.
    lunches = [item(n, f"Lunch {n}", meals=frozenset({Meal.LUNCH})) for n in (5, 6)]
    two = snapshot(deli, *lunches, *dinners, meal=Meal.LUNCH, **eaten)
    ranked = rank(two)
    assert sorted(ids(ranked)[:2]) == [5, 6] and ids(ranked)[2] in {2, 3, 4}
    assert [r.for_meal for r in ranked] == [True, True, False]
    # Everything was eaten inside the window: repeats come back, the meal's first.
    recent = dict.fromkeys(range(1, 7), 1)
    again = replace(two, recent_items=recent, last_eaten_days=recent)
    assert sorted(ids(rank(again))) == [1, 5, 6] and all(r.for_meal for r in rank(again))
    assert [r.for_meal for r in rank(replace(again, limit=4))][-1] is False


def test_join_names() -> None:
    assert join_names(["A"]) == "A"
    assert join_names(["A", "B"]) == "A and B"
    assert join_names(["A", "B", "C"]) == "A, B, and C"


# Properties ------------------------------------------------------------------------------------

BATCHES = 8
SEEDS_PER_BATCH = 100
TAGS = list(range(1, 13))
CUISINES = [1, 2, 3, 4]
DIETARY = [10, 11, 12]


def random_snapshot(rng: random.Random) -> RankingSnapshot:
    items = []
    for item_id in range(1, rng.randint(1, 14)):
        modes = frozenset(rng.sample(list(MODE_ORDER), rng.randint(1, 3)))  # a home call's ways
        cuisine = rng.choice(CUISINES)
        tags = frozenset({cuisine, *rng.sample(TAGS, rng.randint(0, 3))})
        cooks = frozenset(rng.sample([1, 2, 3, 4], rng.randint(0, 2)))
        meals = frozenset(rng.sample(list(Meal), rng.randint(1, 3)))
        items.append(RankItem(item_id, f"Item {rng.randint(0, 5)}", modes, tags, frozenset({cuisine}), cooks, meals))
    ids = [i.id for i in items]
    pick = lambda pool, k: frozenset(rng.sample(pool, min(len(pool), rng.randint(0, k))))  # noqa: E731
    return RankingSnapshot(
        items=tuple(items),
        preferences=GroupPreferences(
            vetoed_tags=pick(TAGS, 2),
            vetoed_items=pick(ids, 2),
            tag_scores={t: rng.randint(-6, 6) for t in pick(TAGS, 5)},
            item_scores={i: rng.randint(-6, 6) for i in pick(ids, 5)},
        ),
        coverage=Coverage(
            cooks=tuple(pick([1, 2, 3, 4], 2)), pickups=tuple(pick([1, 2], 1)), orderers=tuple(pick([1, 3], 1))
        ),
        weights=Weights(*(rng.choice([0.0, 0.5, 1.0, 2.0, 3.0]) for _ in range(6))),
        window_days=rng.randint(1, 14),
        meal=rng.choice(list(Meal)),
        guest_needs=pick(DIETARY, 1),
        default_modes=pick(list(MODE_ORDER), 2),
        recent_items={i: rng.randint(0, 6) for i in pick(ids, 4)},
        recent_cuisines={c: rng.randint(0, 6) for c in pick(CUISINES, 2)},
        last_eaten_days={i: rng.randint(0, 60) for i in pick(ids, 8)},
        suggesters={i: ("Alex",) * rng.randint(1, 2) for i in pick(ids, 2)},
        member_names={1: "Alex", 2: "Sam", 3: "Kim", 4: "Lee"},
        cuisine_names={c: f"Cuisine {c}" for c in CUISINES},
        limit=rng.randint(1, 5),
        taken=pick(ids, 3),
        temperature=rng.choice([0.0, 0.5, 1.0, 3.0]),
        seed=rng.getrandbits(64),
    )


def by_id(snap: RankingSnapshot) -> dict[int, RankItem]:
    return {i.id: i for i in snap.items}


@pytest.mark.parametrize("batch", range(BATCHES))
def test_properties(batch: int) -> None:
    for seed in range(batch * SEEDS_PER_BATCH, (batch + 1) * SEEDS_PER_BATCH):
        try:
            check_properties(seed)
        except AssertionError as exc:
            raise AssertionError(f"ranking property failed for seed {seed}") from exc


def check_properties(seed: int) -> None:
    snap = random_snapshot(random.Random(seed))  # noqa: S311 - reproducible test data
    items = by_id(snap)
    ranked = rank(snap)
    assert len(ranked) <= snap.limit
    eligible_any = [
        (i, m)
        for i in snap.items
        for m in i.modes
        if i.id not in snap.taken
        and not snap.preferences.vetoes(i)
        and snap.guest_needs <= i.tag_ids
        and snap.coverage.covers(m, i.cook_ids)
    ]
    # Items for the call's meal, then a top-up from the rest (#72), after the variety window,
    # which applies once across every meal (FR-31).
    fresh_exists = any(i.id not in snap.recent_items for i, _ in eligible_any)
    pool = {i.id for i, _ in eligible_any if i.id not in snap.recent_items or not fresh_exists}
    pools = {fm: {i for i in pool if (snap.meal in items[i].meals) is fm} for fm in (True, False)}
    matched = min(snap.limit, len(pools[True]))
    topped = min(snap.limit - matched, len(pools[False]))
    # One pick per place (#77), none of them taken already, and as many as the limit allows.
    assert len({p.item_id for p in ranked}) == len(ranked) == matched + topped
    # The meal's picks come first, and a top-up only when too few of them fit.
    assert [p.for_meal for p in ranked] == [True] * matched + [False] * topped
    assert all(p.item_id in pools[p.for_meal] for p in ranked)
    assert all((snap.meal in items[p.item_id].meals) is p.for_meal for p in ranked)
    for proposal in ranked:
        chosen = items[proposal.item_id]
        assert proposal.item_id not in snap.taken
        # The item's best mode by its mode components, ties going to the earlier mode.
        modes = [m for i, m in eligible_any if i.id == chosen.id]
        mode_score = {m: round(sum(components(chosen, m, snap)[c] for c in MODE_COMPONENTS), 6) for m in modes}
        assert mode_score[proposal.mode] == max(mode_score.values())
        assert all(
            MODE_ORDER.index(proposal.mode) < MODE_ORDER.index(m)
            for m in modes
            if m is not proposal.mode and mode_score[m] == mode_score[proposal.mode]
        )
        # No vetoed item or tag ever appears.
        assert proposal.item_id not in snap.preferences.vetoed_items
        assert not chosen.tag_ids & snap.preferences.vetoed_tags
        # No uncovered mode ever appears, and the item supports the mode.
        assert proposal.mode in chosen.modes
        assert snap.coverage.covers(proposal.mode, chosen.cook_ids)
        # Guest dietary needs are always satisfied.
        assert snap.guest_needs <= chosen.tag_ids
        # A same-window repeat appears only when nothing else is eligible, for any meal.
        if proposal.item_id in snap.recent_items:
            assert not fresh_exists
        # A top-up says what the item is usually for, first.
        assert proposal.for_meal or proposal.reasons[0].startswith("Usually for ")
        # Every proposal explains itself, and reasons never name a veto.
        assert proposal.reasons and all("veto" not in r.lower() for r in proposal.reasons)
    # Something eligible always yields at least one proposal.
    assert bool(ranked) == bool(eligible_any and snap.limit)
    # Deterministic: the same snapshot, with items in any order, ranks the same.
    reorder = random.Random(seed + 1)  # noqa: S311 - reproducible test data
    shuffled = replace(snap, items=tuple(reorder.sample(snap.items, len(snap.items))))
    assert rank(shuffled) == ranked == rank(snap)
    guaranteed = max(snap.limit - 1, 0)  # suggestions can't fill the whole vote (step 5)
    for for_meal in (True, False):
        group = [p for p in ranked if p.for_meal is for_meal]
        # Suggestions that pass every filter come first, as many as there's room for, which is
        # ``limit - 1`` across both groups. The rest of them join the draw.
        suggested = {i for i in pools[for_meal] if snap.suggesters.get(i)}
        count = min(len(group), len(suggested), guaranteed)
        lead = group[:count]
        assert all(p.item_id in suggested for p in lead)
        guaranteed -= count
        # The best suggestions, by score.
        left_out = [p.score for p in rank(replace(snap, limit=99)) if p.item_id in suggested and p not in lead]
        assert all(p.score >= max(left_out, default=-math.inf) for p in lead)
        # Equals counts the group's candidates with the same score.
        assert all(p.equals >= 1 for p in group)
        # At temperature 0, score order within each part.
        if snap.temperature == 0:
            for part in (lead, group[len(lead) :]):
                assert [p.score for p in part] == sorted((p.score for p in part), reverse=True)


@pytest.mark.parametrize("seed", range(20))
def test_a_repeated_cuisine_never_outranks_an_equivalent_novel_one(seed: int) -> None:
    """ADR 0005's example property, at temperature 0: two items alike except that one's cuisine
    was eaten recently never score the other way round, and a better score comes first. Above
    0, the recent one is only less likely to come first (ADR 0007)."""
    rng = random.Random(seed)  # noqa: S311 - reproducible test data
    weights = Weights(*(rng.choice([0.0, 1.0, 2.0, 3.0]) for _ in range(6)))
    fresh = item(1, "Same", cuisine=THAI)
    repeat = item(2, "Same", cuisine=MEXICAN)
    recent = {MEXICAN: rng.randint(0, 6)}
    snap = snapshot(fresh, repeat, weights=weights, recent_cuisines=recent, limit=2, temperature=0, seed=seed)
    ranked = rank(snap)
    scores = {r.item_id: r.score for r in ranked}
    assert scores[1] >= scores[2]
    if scores[1] > scores[2]:
        assert ids(ranked) == [1, 2]


# How often the draw picks each place --------------------------------------------------------------
# Thousands of draws, so the bounds are loose: several standard deviations wide, never flaky.

DRAWS = 2000


def draws(snap: RankingSnapshot) -> list[list[int]]:
    """``snap`` ranked for ``DRAWS`` calls, each with its own seed, as the app derives them."""
    return [ids(rank(replace(snap, seed=ranking_seed(1, event, 1)))) for event in range(DRAWS)]


def test_equal_places_are_picked_about_equally_often() -> None:
    places = [item(n, f"Place {n}", cuisine=100 + n) for n in range(1, 11)]
    results = draws(snapshot(*places))
    picked = Counter(i for result in results for i in result)
    first = Counter(result[0] for result in results)
    expected = DRAWS * 3 / 10  # 600, with a standard deviation of about 20
    assert all(abs(picked[n] - expected) < 120 for n in range(1, 11)), picked
    assert all(abs(first[n] - DRAWS / 10) < 80 for n in range(1, 11)), first  # 200, sd about 13


def test_names_dont_matter() -> None:
    """#78: with a fresh catalog, every place scores the same, and the first three alphabetically
    used to be the vote every time. Now "A" is no likelier than "Z"."""
    places = [item(n, chr(ord("A") + n - 1), cuisine=100 + n) for n in range(1, 27)]
    results = draws(snapshot(*places))
    picked = Counter(i for result in results for i in result)
    expected = DRAWS * 3 / 26  # about 231, sd about 14
    assert abs(picked[1] - expected) < 70 and abs(picked[26] - expected) < 70, picked
    assert max(picked.values()) - min(picked.values()) < 140, picked


@pytest.mark.parametrize(("gap", "temperature"), [(1, 1.0), (2, 1.0), (1, 0.5), (2, 2.0)])
def test_a_better_score_is_picked_more_often_by_the_softmax(gap: int, temperature: float) -> None:
    """Two places, one pick: the better one wins with probability e^(gap/T) / (1 + e^(gap/T))."""
    better, worse = item(1, "Better", cuisine=THAI), item(2, "Worse", cuisine=MEXICAN)
    snap = snapshot(better, worse, preferences=GroupPreferences(item_scores={1: gap}), limit=1, temperature=temperature)
    share = sum(result == [1] for result in draws(snap)) / DRAWS
    odds = math.exp(gap / temperature)
    assert abs(share - odds / (1 + odds)) < 0.04  # sd at most about 0.011


def test_a_two_point_gap_in_a_crowd() -> None:
    """One place 2 points better among nine equals, three picks: it's in far more often."""
    places = [item(n, f"Place {n}", cuisine=100 + n) for n in range(1, 11)]
    snap = snapshot(*places, preferences=GroupPreferences(item_scores={1: 2}))
    results = draws(snap)
    first = sum(result[0] == 1 for result in results) / DRAWS
    assert abs(first - math.exp(2) / (math.exp(2) + 9)) < 0.04  # about 0.45
    assert sum(1 in result for result in results) / DRAWS > 0.75


def vote_odds(
    cuisines: dict[int, frozenset[int]], picks: int, picked: tuple[int, ...] = ()
) -> dict[tuple[int, ...], float]:
    """Exactly how likely each ordered vote is when every candidate scores the same: each draw
    gives a candidate weight 0.3 for every earlier pick it shares a cuisine with (step 7),
    0.3 written out here so a changed ``SAME_CUISINE_FACTOR`` fails the tests. ``picked`` are
    earlier picks from another group; they count for the damping but aren't candidates."""
    found: dict[tuple[int, ...], float] = {}

    def draw(votes: tuple[int, ...], chance: float) -> None:
        if len(votes) == picks:
            found[votes] = chance
            return
        weights = {
            i: 0.3 ** sum(1 for p in (*picked, *votes) if cuisines[p] & cuisines[i])
            for i in cuisines
            if i not in votes and i not in picked
        }
        total = sum(weights.values())
        for i, weight in weights.items():
            draw((*votes, i), chance * weight / total)

    draw((), 1.0)
    return found


def test_a_vote_rarely_repeats_a_cuisine_when_others_fit() -> None:
    """After a pick, places sharing its cuisine keep 0.3 of their weight. Three Thai and three
    Mexican places, all equal, two picks: without the damping the second pick would share the
    first's cuisine 2 times in 5."""
    thai = [item(n, f"Thai {n}", cuisine=THAI) for n in (1, 2, 3)]
    mexican = [item(n, f"Mexican {n}", cuisine=MEXICAN) for n in (4, 5, 6)]
    results = draws(snapshot(*thai, *mexican, limit=2))
    same = sum((a <= 3) == (b <= 3) for a, b in results) / DRAWS
    expected = 2 * 0.3 / (2 * 0.3 + 3)  # about 0.17, with the factor written out
    assert abs(same - expected) < 0.04


def test_damping_compounds_for_each_pick_a_place_shares_a_cuisine_with() -> None:
    """Three picks, three cuisines: a place in all three cuisines shares one with each of the first
    two picks, so its weight is 0.3 squared by the third draw. Damping it once, or not at all, gives
    a very different chance of it coming last (0.151 and 0.25 against 0.054)."""
    everything = RankItem(9, "Everything", frozenset({Mode.PICKUP}), frozenset(), frozenset({1, 2, 3}))
    singles = [item(n, f"Single {n}", cuisine=n) for n in (1, 2, 3)]
    cuisines = {i.id: i.cuisine_ids for i in (*singles, everything)}
    exact = vote_odds(cuisines, 3)
    where = [sum(p for votes, p in exact.items() if 9 in votes and votes.index(9) == n) for n in range(3)]
    absent = 1 - sum(where)
    assert [round(w, 3) for w in where] == [0.25, 0.098, 0.054] and round(absent, 3) == 0.598
    results = draws(snapshot(*singles, everything, limit=3))
    for n in range(3):
        assert abs(sum(r.index(9) == n for r in results if 9 in r) / DRAWS - where[n]) < 0.03
    assert abs(sum(9 not in r for r in results) / DRAWS - absent) < 0.04


def test_the_top_up_damps_places_sharing_a_cuisine_with_a_pick_for_the_meal() -> None:
    """One dinner place, Thai, then a top-up of lunch places: two Thai and two Mexican. The
    top-up's first draw damps the Thai ones for sharing the dinner pick's cuisine, so a Thai one
    comes first 2 * 0.3 times in (2 * 0.3 + 2), not 1 time in 2."""
    lunch = frozenset({Meal.LUNCH})
    dinner = item(1, "Thai dinner", cuisine=THAI)
    thai = [item(n, f"Thai lunch {n}", cuisine=THAI, meals=lunch) for n in (2, 3)]
    mexican = [item(n, f"Mexican lunch {n}", cuisine=MEXICAN, meals=lunch) for n in (4, 5)]
    cuisines = {i.id: i.cuisine_ids for i in (dinner, *thai, *mexican)}
    exact = vote_odds(cuisines, 2, picked=(1,))
    first_thai = sum(p for votes, p in exact.items() if votes[0] in (2, 3))
    assert round(first_thai, 4) == round(2 * 0.3 / (2 * 0.3 + 2), 4)  # 0.2308
    results = draws(snapshot(dinner, *thai, *mexican, limit=3))
    assert all(r[0] == 1 for r in results)
    assert abs(sum(r[1] in (2, 3) for r in results) / DRAWS - first_thai) < 0.04
    both_thai = sum(p for votes, p in exact.items() if set(votes) == {2, 3})
    assert abs(sum({r[1], r[2]} == {2, 3} for r in results) / DRAWS - both_thai) < 0.03


def test_no_weight_overflows_or_vanishes() -> None:
    """Weights are compared as logs, so a tiny temperature and a big gap still draw the best."""
    places = [item(n, f"Place {n}", cuisine=100 + n) for n in range(1, 6)]
    strong = GroupPreferences(item_scores={1: 6, 2: -6}, tag_scores={101: 6})
    snap = snapshot(*places, preferences=strong, weights=Weights(soft_preference=10), temperature=0.001)
    assert all(ids(rank(replace(snap, seed=seed)))[0] == 1 for seed in range(20))
    hot = replace(snap, temperature=3.0)
    assert len(rank(hot)) == 3


# A shuffle's redraw (FR-61, #290) ------------------------------------------------------------------

LUNCH_ONLY = frozenset({Meal.LUNCH})


def drawn(snap: RankingSnapshot, shown: dict[int, int]) -> list[int]:
    return [r.item_id for r in redraw(snap, shown)]


def test_a_redraw_takes_unseen_places_for_the_meal_first() -> None:
    """(a) Unseen places for the meal fill the slots: none shown comes back, nor a top-up."""
    places = [item(n, f"P{n}") for n in range(1, 6)] + [item(9, "Lunch", meals=LUNCH_ONLY)]
    assert sorted(drawn(snapshot(*places, limit=2), {1: 0, 2: 1, 3: 1})) == [4, 5]


def test_a_redraw_takes_unseen_places_for_another_meal_before_any_shown_place() -> None:
    """(b) Short of unseen places for the meal, the top-up of unseen places for other meals
    comes before any place shown already, so nothing is refused while an unseen place fits."""
    places = [item(n, f"P{n}") for n in range(1, 5)] + [item(n, f"L{n}", meals=LUNCH_ONLY) for n in (8, 9)]
    picks = redraw(snapshot(*places, limit=3), {1: 0, 2: 0, 3: 1})
    assert picks[0].item_id == 4 and sorted(r.item_id for r in picks[1:]) == [8, 9]
    assert [r.for_meal for r in picks] == [True, False, False]


def test_a_redraw_brings_back_the_oldest_shown_first_the_meals_before_its_others() -> None:
    """(c) With nothing unseen left, shown places come back a count at a time, oldest first,
    and within a count, its places for the meal before those for other meals."""
    places = [item(1, "P1"), item(2, "P2"), item(3, "P3"), item(7, "L7", meals=LUNCH_ONLY), item(8, "P8")]
    shown = {7: 0, 1: 0, 2: 1, 3: 1, 8: 2}
    assert drawn(snapshot(*places, limit=1), shown) == [1]
    assert drawn(snapshot(*places, limit=2), shown) == [1, 7]
    assert sorted(drawn(snapshot(*places, limit=4), shown)) == [1, 2, 3, 7]


def test_a_redraw_brings_back_the_places_just_drawn_away_last_of_all() -> None:
    """(d) The places just drawn away have the newest count: they come back only once every
    other place, for any meal, is drawn."""
    places = [item(1, "Just 1"), item(2, "Just 2"), item(3, "Old"), item(9, "Lunch", meals=LUNCH_ONLY)]
    shown = {1: 2, 2: 2, 3: 0}
    assert sorted(drawn(snapshot(*places, limit=2), shown)) == [3, 9]
    picks = drawn(snapshot(*places, limit=3), shown)
    assert sorted(picks[:2]) == [3, 9] and picks[2] in {1, 2}
    assert drawn(snapshot(*places, limit=3, taken=frozenset({1, 2, 3, 9})), shown) == []


def test_a_redraw_never_draws_a_place_twice_or_one_taken() -> None:
    places = [item(n, f"P{n}") for n in range(1, 7)]
    picks = drawn(snapshot(*places, limit=6, taken=frozenset({6})), {1: 0, 2: 1, 3: 2})
    assert sorted(picks) == [1, 2, 3, 4, 5] and len(picks) == len(set(picks))
    assert sorted(picks[:2]) == [4, 5] and picks[2:] == [1, 2, 3]
