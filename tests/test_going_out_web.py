# SPDX-License-Identifier: AGPL-3.0-or-later
"""Going out to eat (#57) on the web: the catalog's dine-in way, nominating and taking it back
on the answer card, In, at home and Go out, and the tie's choice, through the browser's door."""

from __future__ import annotations

import re
from datetime import timedelta
from html import unescape

import pytest
from fastapi.testclient import TestClient

from dinnerbell.config import Settings
from dinnerbell.db.models import AuditRow, CatalogItemRow, EventRow, NominationRow, ResponseRow, TagRow
from dinnerbell.domain.going_out import STAYING_IN_NOTE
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


def test_the_catalog_form_marks_a_place_dine_in(admin: TestClient, migrated: Settings) -> None:
    (taco,) = [i for i in rows(migrated, CatalogItemRow) if i.name == "Taco Place"]
    assert sorted(taco.modes) == ["dine_in", "pickup"]
    form = page(admin.get(f"/catalog/items/{taco.id}"))
    assert re.search(r'value="dine_in" checked> Dine in', form)


def test_nominate_and_take_it_back(admin: TestClient, migrated: Settings) -> None:
    event_id = start(admin)
    card = htmx(admin, f"/events/{event_id}/respond", {"status": "in", "from": "today"}).text
    assert "Going out?" in card and "Nominate a place to go out" in card
    assert current(card) == ["In"] and ">In, at home<" not in page_text(card)
    (taco,) = [i for i in rows(migrated, CatalogItemRow) if i.name == "Taco Place"]
    assert f'<option value="{taco.id}">Taco Place</option>' in card
    form = card.split(f'action="/events/{event_id}/nominate"')[1].split("</form>")[0]
    assert ">Siam Garden</option>" not in form  # only places marked dine-in

    card = htmx(admin, f"/events/{event_id}/nominate", {"item_id": str(taco.id), "run": "1", "from": "today"}).text
    assert current(card) == ["Go out"]
    assert "In, at home" in page_text(card) and "nominated by" in card
    (nomination,) = rows(migrated, NominationRow)
    (response,) = rows(migrated, ResponseRow)
    assert response.going_out

    card = htmx(admin, f"/events/{event_id}/respond", {"status": "in", "from": "today"}).text
    assert current(card) == ["Go out"]  # a plain In, as from an old page or Slack, keeps Go out
    card = htmx(admin, f"/events/{event_id}/respond", {"status": "in", "going_out": "0", "from": "today"}).text
    assert current(card) == ["In, at home"]
    card = htmx(admin, f"/events/{event_id}/respond", {"status": "in", "going_out": "1", "from": "today"}).text
    assert current(card) == ["Go out"]

    card = htmx(admin, f"/events/{event_id}/nominations/{nomination.id}/withdraw", {"run": "1", "from": "today"})
    assert card.status_code == 200 and "nominated by" not in card.text
    assert rows(migrated, NominationRow) == []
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
    assert "Home or out?" in html and "If nobody does, the household goes out." in html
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


def going_out_rows(settings: Settings) -> tuple[object, ...]:
    (event,) = rows(settings, EventRow)
    answers = [(r.member_id, r.status, r.going_out) for r in rows(settings, ResponseRow)]
    nominations = [(n.id, n.item_id) for n in rows(settings, NominationRow)]
    return (event.version, event.going_out, answers, nominations, len(rows(settings, AuditRow)))


def test_the_going_out_posts_refuse_a_missing_or_wrong_csrf_token(admin: TestClient, migrated: Settings) -> None:
    """Nominating, taking a nomination back, and choosing home or out each need the session's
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
    """More answered Go out, but Sam vetoed the only place's cuisine since: the call goes on at
    home, and its page says why, above the picks."""
    invite(admin, SAM, "Sam")
    event_id = start(admin)
    submit(admin, f"/events/{event_id}/respond", {"status": "in"})
    submit(admin, f"/events/{event_id}/offer", {"role": "pickup", "offered": "1"})
    (taco,) = [i for i in rows(migrated, CatalogItemRow) if i.name == "Taco Place"]
    assert submit(admin, f"/events/{event_id}/nominate", {"item_id": str(taco.id), "run": "1"}).status_code == 303
    sign_in_as(admin, provider, SAM)
    submit(admin, f"/events/{event_id}/respond", {"status": "in", "going_out": "1"})
    mexican = next(t for t in rows(migrated, TagRow) if t.name == "Mexican")
    assert submit(admin, "/preferences/stance", {"target": f"tag:{mexican.id}", "level": "veto"}).status_code < 400
    clock.advance(timedelta(minutes=90))
    tick(admin, clock)
    (event,) = rows(migrated, EventRow)
    assert (event.state, event.going_out) == ("voting", "no_place")
    html = page_text(page(admin.get(f"/events/{event_id}")))
    assert f'<p class="small going-out-note">{STAYING_IN_NOTE}</p>' in html
    assert "<h3>Proposals</h3>" in html and "Siam Garden" in html
