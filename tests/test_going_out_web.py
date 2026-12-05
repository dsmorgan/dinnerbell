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
from dinnerbell.db.models import AuditRow, CatalogItemRow, EventRow, NominationRow, ResponseRow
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
    assert current(card) == ["In, at home"]
    card = htmx(admin, f"/events/{event_id}/respond", {"status": "in", "going_out": "1", "from": "today"}).text
    assert current(card) == ["Go out"]

    card = htmx(admin, f"/events/{event_id}/nominations/{nomination.id}/withdraw", {"run": "1", "from": "today"})
    assert card.status_code == 200 and "nominated by" not in card.text
    assert rows(migrated, NominationRow) == []
    missing = htmx(admin, f"/events/{event_id}/nominate", {"from": "today"})
    assert missing.status_code == 400  # every card writes the run


def test_a_tie_on_the_card_and_the_choice(
    admin: TestClient, provider: FakeProvider, migrated: Settings, clock: FakeClock
) -> None:
    invite(admin, SAM, "Sam")
    event_id = start(admin)
    submit(admin, f"/events/{event_id}/respond", {"status": "in"})
    submit(admin, f"/events/{event_id}/offer", {"role": "pickup", "offered": "1"})
    submit(admin, f"/events/{event_id}/nominate", {"dinnerbell_picks": "1", "run": "1"})
    sign_in_as(admin, provider, SAM)
    submit(admin, f"/events/{event_id}/respond", {"status": "in"})
    clock.advance(timedelta(minutes=90))
    tick(admin, clock)
    (event,) = rows(migrated, EventRow)
    assert (event.state, event.going_out) == ("voting", "tied")
    html = page(admin.get(f"/events/{event_id}"))
    assert "Home or out?" in html and "If nobody does, the household goes out." in html
    assert "<h3>Proposals</h3>" not in html  # nothing to vote on until someone chooses
    if event.coordinator_id != next(r.member_id for r in rows(migrated, ResponseRow) if r.member_id != 1):
        assert "Stay in" not in html  # Sam isn't coordinating and isn't an admin
        sign_in(admin, provider)
    chosen = htmx(admin, f"/events/{event_id}/going-out", {"way": "home", "run": "1", "from": "today"})
    assert chosen.status_code == 200, page(chosen)
    assert "Home or out?" not in chosen.text and "<h3>Proposals</h3>" in chosen.text
    (event,) = rows(migrated, EventRow)
    assert event.going_out == "home"
    (audit,) = [a for a in rows(migrated, AuditRow) if a.action == "event.going_out_chosen"]
    assert audit.payload["out"] is False
    bad = htmx(admin, f"/events/{event_id}/going-out", {"way": "sideways", "run": "1", "from": "today"})
    assert bad.status_code == 400
