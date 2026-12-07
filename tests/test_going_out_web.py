# SPDX-License-Identifier: AGPL-3.0-or-later
"""Going out to eat (#57) on the web: the catalog's **Go out** way, nominating and taking it back
on the answer card, I'll go out, offers to go out, and the tie's choice, through the browser's
door."""

from __future__ import annotations

import re
from datetime import timedelta
from html import unescape

import pytest
from fastapi.testclient import TestClient

from dinnerbell.config import Settings
from dinnerbell.db.models import AuditRow, CatalogItemRow, EventRow, NominationRow, ResponseRow, TagRow
from dinnerbell.domain import labels
from dinnerbell.domain.going_out import STAYING_IN_NOTE
from dinnerbell.web.routes.events import GOING_OUT_SAID
from tests.conftest import invite, page, sign_in
from tests.support.clock import FakeClock
from tests.support.fake_oidc import FakeProvider
from tests.support.web import add_item, htmx, submit
from tests.test_auth_flow import rows
from tests.test_events_web import sign_in_as, start, tick

SAM = "sam@example.com"


@pytest.fixture
def admin(client: TestClient, provider: FakeProvider) -> TestClient:
    sign_in(client, provider)
    add_item(client, "Siam Garden", cuisines="Thai")
    response = add_item(client, "Taco Place", cuisines="Mexican", modes=["pickup", "dine_in"])
    assert response.status_code == 303, page(response)
    return client


def page_text(html: str) -> str:
    return unescape(html)


def current(card: str) -> list[str]:
    return re.findall(r'aria-current="true">([^<]+)<', page_text(card))


def go_out(card: str) -> bool | None:
    """Whether **I'll go out** is on, or None when the card doesn't have it."""
    found = re.search(r'aria-pressed="(true|false)"[^>]*>\s*I\'ll go out<', page_text(card))
    return None if found is None else found.group(1) == "true"


def groups(html: str) -> dict[str, list[str]]:
    """A catalog menu's option groups, by label."""
    found = re.findall(r'<optgroup label="([^"]+)">(.*?)</optgroup>', page_text(html), re.S)
    return {label: re.findall(r"<option[^>]*>([^<(]+?)(?: \(|<)", options) for label, options in found}


def test_the_catalog_form_marks_a_place_go_out(admin: TestClient, migrated: Settings) -> None:
    (taco,) = [i for i in rows(migrated, CatalogItemRow) if i.name == "Taco Place"]
    assert sorted(taco.modes) == ["dine_in", "pickup"]
    form = page(admin.get(f"/catalog/items/{taco.id}"))
    assert re.search(r'value="dine_in" checked> Go out', form)
    assert labels.DINE_IN_HINT in page_text(form)


def test_a_new_restaurant_starts_with_pickup_only(admin: TestClient) -> None:
    form = page(admin.get("/catalog/new?kind=restaurant"))
    ways = re.findall(r'name="modes" value="(\w+)"( checked)?> ([^<]+)</label>', form)
    assert ways == [("pickup", " checked", "Pickup"), ("delivery", "", "Delivery"), ("dine_in", "", "Go out")]


def test_a_home_meal_never_gets_go_out(admin: TestClient, migrated: Settings) -> None:
    form = page_text(admin.get("/catalog/new?kind=home").text)
    assert 'name="modes"' not in form and labels.DINE_IN_HINT not in form
    assert add_item(admin, "Chicken tacos", kind="home", modes=["dine_in"]).status_code == 303  # crafted
    (tacos,) = [i for i in rows(migrated, CatalogItemRow) if i.name == "Chicken tacos"]
    assert tacos.modes == ["cook"]


def test_the_way_filter_finds_the_places_to_go_out_to(admin: TestClient) -> None:
    html = page(admin.get("/catalog?mode=dine_in"))
    assert '<option value="dine_in" selected>Go out</option>' in html
    assert re.findall(r'class="item-name">([^<]+)<', html) == ["Taco Place"]
    assert '<a class="chip mode" href="/catalog?mode=dine_in">Go out</a>' in html


def test_nominate_and_take_it_back(admin: TestClient, migrated: Settings) -> None:
    event_id = start(admin)
    card = htmx(admin, f"/events/{event_id}/respond", {"status": "in", "from": "today"}).text
    assert "Going out?" in card and "Nominate a place to go out" in card
    assert labels.DINNERBELL_PICKS_HINT in page_text(card)
    assert current(card) == ["In"] and go_out(card) is None  # nothing nominated yet
    (taco,) = [i for i in rows(migrated, CatalogItemRow) if i.name == "Taco Place"]
    form = card.split(f'action="/events/{event_id}/nominate"')[1].split("</form>")[0]
    assert groups(form) == {labels.DINE_IN_PLACES: ["Taco Place"], labels.OTHER_PLACES: ["Siam Garden"]}

    card = htmx(admin, f"/events/{event_id}/nominate", {"item_id": str(taco.id), "run": "1", "from": "today"}).text
    assert current(card) == ["In"] and go_out(card) is True
    assert "nominated by" in card and labels.WOULD_GO_OUT in page_text(card)
    (nomination,) = rows(migrated, NominationRow)
    (response,) = rows(migrated, ResponseRow)
    assert response.going_out

    card = htmx(admin, f"/events/{event_id}/respond", {"status": "in", "from": "today"}).text
    assert go_out(card) is True  # In keeps it
    for offered, on in (("0", False), ("1", True)):
        card = htmx(admin, f"/events/{event_id}/go-out", {"offered": offered, "from": "today"}).text
        assert current(card) == ["In"] and go_out(card) is on
        assert rows(migrated, ResponseRow)[0].going_out is on
        assert f'data-announce="{GOING_OUT_SAID[on]}"' in page_text(card)

    card = htmx(admin, f"/events/{event_id}/nominations/{nomination.id}/withdraw", {"run": "1", "from": "today"})
    assert card.status_code == 200 and "nominated by" not in card.text
    assert rows(migrated, NominationRow) == [] and go_out(card.text) is None
    missing = htmx(admin, f"/events/{event_id}/nominate", {"from": "today"})
    assert missing.status_code == 400  # every card writes the run


@pytest.mark.parametrize("coordinator", ["admin", "sam"])
def test_a_tie_on_the_card_and_the_choice(
    admin: TestClient, provider: FakeProvider, migrated: Settings, clock: FakeClock, coordinator: str
) -> None:
    """Whoever coordinates sees **Stay in** and **Go out**; a member who isn't coordinating and
    isn't an admin doesn't. Each coordinator is claimed, not drawn, so both cases always run."""
    invite(admin, SAM, "Sam")
    event_id = start(admin)
    submit(admin, f"/events/{event_id}/respond", {"status": "in"})
    submit(admin, f"/events/{event_id}/offer", {"role": "pickup", "offered": "1"})
    submit(admin, f"/events/{event_id}/nominate", {"dinnerbell_picks": "1", "run": "1"})
    if coordinator == "admin":
        assert submit(admin, f"/events/{event_id}/coordinate").status_code == 303
    sign_in_as(admin, provider, SAM)
    submit(admin, f"/events/{event_id}/respond", {"status": "in"})
    if coordinator == "sam":
        assert submit(admin, f"/events/{event_id}/coordinate").status_code == 303
    clock.advance(timedelta(minutes=90))
    tick(admin, clock)
    (event,) = rows(migrated, EventRow)
    (sam,) = [r.member_id for r in rows(migrated, ResponseRow) if r.member_id != 1]
    assert (event.state, event.going_out, event.coordinator_id) == (
        "voting",
        "tied",
        1 if coordinator == "admin" else sam,
    )
    html = page(admin.get(f"/events/{event_id}"))
    assert "Home or out?" in html and "If nobody chooses in time, the household goes out." in html
    assert "<h3>Proposals</h3>" not in html  # nothing to vote on until someone chooses
    if coordinator == "admin":
        assert "Stay in" not in html  # Sam isn't coordinating and isn't an admin
        refused = htmx(admin, f"/events/{event_id}/going-out", {"way": "home", "run": "1", "from": "today"})
        assert "Home or out?" in refused.text and rows(migrated, EventRow)[0].going_out == "tied"
        admin.cookies.clear()
        sign_in(admin, provider)  # back as the admin, who coordinates
    else:
        assert "Stay in" in html
    chosen = htmx(admin, f"/events/{event_id}/going-out", {"way": "home", "run": "1", "from": "today"})
    assert chosen.status_code == 200, page(chosen)
    assert "Home or out?" not in chosen.text and "<h3>Proposals</h3>" in chosen.text
    (event,) = rows(migrated, EventRow)
    assert event.going_out == "home"
    (audit,) = [a for a in rows(migrated, AuditRow) if a.action == "event.going_out_chosen"]
    assert (audit.payload["out"], audit.payload["as"]) == (False, "coordinator")
    bad = htmx(admin, f"/events/{event_id}/going-out", {"way": "sideways", "run": "1", "from": "today"})
    assert bad.status_code == 400


def test_a_maybe_who_would_go_out_reads_that_it_counts_once_theyre_in(
    admin: TestClient, provider: FakeProvider
) -> None:
    invite(admin, SAM, "Sam")
    event_id = start(admin)
    submit(admin, f"/events/{event_id}/respond", {"status": "in"})
    submit(admin, f"/events/{event_id}/nominate", {"dinnerbell_picks": "1", "run": "1"})
    sign_in_as(admin, provider, SAM)
    submit(admin, f"/events/{event_id}/respond", {"status": "maybe"})
    for offered, said in (("1", labels.MAYBE_GO_OUT), ("0", GOING_OUT_SAID[False])):
        card = htmx(admin, f"/events/{event_id}/go-out", {"offered": offered, "from": "today"}).text
        assert current(card) == ["Maybe"] and f'data-announce="{said}"' in page_text(card)


@pytest.mark.parametrize(("way", "label"), [("out", "New place"), ("home", "New place or dish")])
def test_adding_to_the_vote_names_only_a_place_when_going_out(
    admin: TestClient, provider: FakeProvider, clock: FakeClock, way: str, label: str
) -> None:
    add_item(admin, "Noodle Bar", cuisines="Thai", modes=["dine_in"])
    invite(admin, SAM, "Sam")
    event_id = start(admin)
    submit(admin, f"/events/{event_id}/respond", {"status": "in"})
    submit(admin, f"/events/{event_id}/offer", {"role": "pickup", "offered": "1"})
    submit(admin, f"/events/{event_id}/nominate", {"dinnerbell_picks": "1", "run": "1"})
    submit(admin, f"/events/{event_id}/coordinate")
    sign_in_as(admin, provider, SAM)
    submit(admin, f"/events/{event_id}/respond", {"status": "in"})
    clock.advance(timedelta(minutes=90))
    tick(admin, clock)
    admin.cookies.clear()
    sign_in(admin, provider)
    card = htmx(admin, f"/events/{event_id}/going-out", {"way": way, "run": "1"}).text
    form = card.split(f'action="/events/{event_id}/proposals"')[1].split("</form>")[0]
    assert f"<span>{label}</span>" in form


def going_out_rows(settings: Settings) -> tuple[object, ...]:
    (event,) = rows(settings, EventRow)
    answers = [(r.member_id, r.status, r.going_out) for r in rows(settings, ResponseRow)]
    nominations = [(n.id, n.item_id) for n in rows(settings, NominationRow)]
    return (event.version, event.going_out, answers, nominations, len(rows(settings, AuditRow)))


def test_the_going_out_posts_refuse_a_missing_or_wrong_csrf_token(admin: TestClient, migrated: Settings) -> None:
    """I'll go out, nominating, taking a nomination back, and choosing home or out each need the session's
    CSRF token, in the form or the header, and change nothing without it."""
    event_id = start(admin)
    submit(admin, f"/events/{event_id}/respond", {"status": "in"})
    (taco,) = [i for i in rows(migrated, CatalogItemRow) if i.name == "Taco Place"]
    assert submit(admin, f"/events/{event_id}/nominate", {"item_id": str(taco.id), "run": "1"}).status_code == 303
    (nomination,) = rows(migrated, NominationRow)
    before = going_out_rows(migrated)
    posts = {
        f"/events/{event_id}/nominate": {"dinnerbell_picks": "1", "run": "1"},
        f"/events/{event_id}/nominations/{nomination.id}/withdraw": {"run": "1"},
        f"/events/{event_id}/going-out": {"way": "home", "run": "1"},
        f"/events/{event_id}/go-out": {"offered": "0"},
    }
    for path, body in posts.items():
        assert admin.post(path, data=body).status_code == 403, path
        assert admin.post(path, data=body | {"csrf_token": "0" * 64}).status_code == 403, path
        wrong = {"HX-Request": "true", "X-CSRF-Token": "nope"}
        assert admin.post(path, data=body, headers=wrong).status_code == 403, path
    assert going_out_rows(migrated) == before
    withdrawn = submit(admin, f"/events/{event_id}/nominations/{nomination.id}/withdraw", {"run": "1"})
    assert withdrawn.status_code == 303 and rows(migrated, NominationRow) == []  # the token is all it lacked


def test_the_call_page_says_why_the_household_eats_at_home(
    admin: TestClient, provider: FakeProvider, migrated: Settings, clock: FakeClock
) -> None:
    """More would go out, but Sam vetoed the only place's cuisine since: the call goes on at
    home, and its page says why, above the picks."""
    invite(admin, SAM, "Sam")
    event_id = start(admin)
    submit(admin, f"/events/{event_id}/respond", {"status": "in"})
    submit(admin, f"/events/{event_id}/offer", {"role": "pickup", "offered": "1"})
    (taco,) = [i for i in rows(migrated, CatalogItemRow) if i.name == "Taco Place"]
    assert submit(admin, f"/events/{event_id}/nominate", {"item_id": str(taco.id), "run": "1"}).status_code == 303
    sign_in_as(admin, provider, SAM)
    submit(admin, f"/events/{event_id}/go-out", {"offered": "1"})
    mexican = next(t for t in rows(migrated, TagRow) if t.name == "Mexican")
    assert submit(admin, "/preferences/stance", {"target": f"tag:{mexican.id}", "level": "veto"}).status_code < 400
    clock.advance(timedelta(minutes=90))
    tick(admin, clock)
    (event,) = rows(migrated, EventRow)
    assert (event.state, event.going_out) == ("voting", "no_place")
    html = page_text(page(admin.get(f"/events/{event_id}")))
    assert f'<p class="small going-out-note">{STAYING_IN_NOTE}</p>' in html
    assert "<h3>Proposals</h3>" in html and "Siam Garden" in html


def out_offer(**changes: str) -> dict[str, str]:
    base = {"slot": "dinner", "day": "2026-10-22", "mode": "dine_in", "at": "18:30", "capacity": "2"}
    return base | changes


def test_an_offer_to_go_out_joins_an_open_call_as_a_nomination(admin: TestClient, migrated: Settings) -> None:
    event_id = start(admin)
    form = page(admin.get("/")).split('action="/offers"')[1].split("</form>")[0]
    assert '<option value="dine_in">' in form and labels.OFFER_SPARE in page_text(form)
    assert groups(form) == {labels.DINE_IN_PLACES: ["Taco Place"], labels.OTHER_PLACES: ["Siam Garden"]}
    response = submit(admin, "/offers", out_offer(free_text="siam garden"))  # known, so no cuisine
    assert response.status_code == 303 and response.headers["location"] == f"/events/{event_id}"
    (nomination,) = rows(migrated, NominationRow)
    (garden,) = [i for i in rows(migrated, CatalogItemRow) if i.name == "Siam Garden"]
    assert nomination.item_id == garden.id and rows(migrated, ResponseRow)[0].going_out
    refused = submit(admin, "/offers", out_offer(free_text="Siam Garden"))
    assert refused.status_code == 409 and "already" in page_text(page(refused))


def test_an_offer_to_go_out_on_its_own_has_seats(admin: TestClient, migrated: Settings) -> None:
    (taco,) = [i for i in rows(migrated, CatalogItemRow) if i.name == "Taco Place"]
    response = submit(admin, "/offers", out_offer(item_id=str(taco.id)))
    html = page_text(page(admin.get(response.headers["location"])))
    assert "is going out to" in html and "2 seats spare" in html and "serving" not in html
