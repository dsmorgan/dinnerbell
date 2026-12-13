# SPDX-License-Identifier: AGPL-3.0-or-later
"""An inviter changes their guest's dietary needs on the call's page (FR-57, #400): only whoever
invited the guest, only for a guest without Slack, only while answers are open, and audited as an
admin's change is, with ``by`` ``inviter``. An admin still changes any guest's on Admin > Members."""

from __future__ import annotations

import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from dinnerbell.config import Settings
from dinnerbell.db.models import AuditRow, EventRow, MemberRow, TagRow
from tests.conftest import invite, page, sign_in
from tests.support.clock import FakeClock
from tests.support.fake_oidc import FakeProvider
from tests.support.web import add_item, htmx, submit
from tests.test_auth_flow import member, rows
from tests.test_events_web import sign_in_as, start, tick

SAM = "sam@example.com"


@pytest.fixture
def admin(client: TestClient, provider: FakeProvider) -> TestClient:
    sign_in(client, provider)
    add_item(client, "Taco Place", cuisines="Mexican")
    for name in ("Vegetarian", "Vegan"):
        assert submit(client, "/catalog/tags", {"kind": "dietary", "name": name}).status_code == 303
    invite(client, SAM, "Sam")
    return client


def tag_ids(settings: Settings) -> dict[str, int]:
    return {t.name: t.id for t in rows(settings, TagRow)}


def jo(settings: Settings) -> MemberRow:
    return next(m for m in rows(settings, MemberRow) if m.display_name == "Jo")


def invite_jo(client: TestClient, event_id: int) -> int:
    response = htmx(client, f"/events/{event_id}/guests", {"name": "Jo", "run": "1", "from": "event"})
    assert response.status_code == 200, page(response)
    return int(re.findall(rf"/events/{event_id}/guests/(\d+)/answer", response.text)[0])


def back_as_admin(client: TestClient, provider: FakeProvider) -> None:
    client.cookies.clear()
    assert sign_in(client, provider).status_code == 303


def needs_path(event_id: int, guest_id: int) -> str:
    return f"/events/{event_id}/guests/{guest_id}/needs"


def test_the_inviter_changes_their_guests_needs_on_the_call(
    admin: TestClient, provider: FakeProvider, migrated: Settings
) -> None:
    tags = tag_ids(migrated)
    event_id = start(admin)
    sign_in_as(admin, provider, SAM)
    guest_id = invite_jo(admin, event_id)
    html = page(admin.get(f"/events/{event_id}"))
    assert "Change Jo's dietary needs" in html and f'action="{needs_path(event_id, guest_id)}"' in html
    form = html.split(f'action="{needs_path(event_id, guest_id)}"', 1)[1].split("</form>", 1)[0]
    assert '<button type="submit" class="button primary">Save needs</button>' in form  # its form's only submit (#447)

    response = submit(admin, needs_path(event_id, guest_id), {"needs": [str(tags["Vegetarian"])], "run": "1"})
    assert response.status_code == 303, page(response)
    assert jo(migrated).dietary_needs == [tags["Vegetarian"]]
    [saved] = [a for a in rows(migrated, AuditRow) if a.action == "guest.updated"]
    assert saved.actor_member_id == member(migrated, SAM).id and saved.target == f"member:{guest_id}"
    assert saved.payload == {"name": "Jo", "dietary_needs": [tags["Vegetarian"]], "by": "inviter"}
    html = page(admin.get(f"/events/{event_id}"))
    assert "Needs Vegetarian" in html and f'value="{tags["Vegetarian"]}" checked' in html


def test_someone_who_didnt_invite_the_guest_is_refused_an_admin_included(
    admin: TestClient, provider: FakeProvider, migrated: Settings
) -> None:
    tags = tag_ids(migrated)
    event_id = start(admin)
    sign_in_as(admin, provider, SAM)
    guest_id = invite_jo(admin, event_id)
    back_as_admin(admin, provider)  # who didn't invite Jo
    html = page(admin.get(f"/events/{event_id}"))
    assert "Change Jo's dietary needs" not in html
    refused = submit(admin, needs_path(event_id, guest_id), {"needs": [str(tags["Vegan"])], "run": "1"})
    assert refused.status_code == 409 and "Only whoever invited them" in page(refused)
    assert jo(migrated).dietary_needs == []
    assert not [a for a in rows(migrated, AuditRow) if a.action == "guest.updated"]


def test_the_inviter_is_refused_once_answers_close(
    admin: TestClient, provider: FakeProvider, migrated: Settings, clock: FakeClock
) -> None:
    tags = tag_ids(migrated)
    event_id = start(admin)
    submit(admin, f"/events/{event_id}/respond", {"status": "in"})
    submit(admin, f"/events/{event_id}/offer", {"role": "pickup", "offered": "1"})
    guest_id = invite_jo(admin, event_id)
    clock.advance(timedelta(minutes=90))
    tick(admin, clock)
    assert rows(migrated, EventRow)[0].state != "collecting"
    assert "Change Jo's dietary needs" not in page(admin.get(f"/events/{event_id}"))
    refused = submit(admin, needs_path(event_id, guest_id), {"needs": [str(tags["Vegan"])], "run": "1"})
    assert refused.status_code == 409 and "while its answers are open" in page(refused)
    assert jo(migrated).dietary_needs == []


def test_an_admin_still_changes_any_guests_needs_on_admin_members(
    admin: TestClient, provider: FakeProvider, migrated: Settings
) -> None:
    tags = tag_ids(migrated)
    event_id = start(admin)
    sign_in_as(admin, provider, SAM)
    guest_id = invite_jo(admin, event_id)
    back_as_admin(admin, provider)
    data = {"display_name": "Jo", "dietary_needs": [str(tags["Vegan"])]}
    assert submit(admin, f"/admin/guests/{guest_id}", data).status_code == 303
    assert jo(migrated).dietary_needs == [tags["Vegan"]]
    [saved] = [a for a in rows(migrated, AuditRow) if a.action == "guest.updated"]
    assert "by" not in saved.payload


def test_the_inviter_is_refused_for_a_guest_with_slack_and_sees_no_form(
    admin: TestClient, provider: FakeProvider, migrated: Settings
) -> None:
    """A guest with Slack keeps sole control of their own needs."""
    tags = tag_ids(migrated)
    assert submit(admin, "/admin/guests", {"display_name": "Pat"}).status_code == 303
    pat = next(m for m in rows(migrated, MemberRow) if m.display_name == "Pat").id
    assert submit(admin, f"/admin/guests/{pat}/slack", {"slack_user_id": "U07PAT"}).status_code == 303
    event_id = start(admin)
    sign_in_as(admin, provider, SAM)
    response = htmx(admin, f"/events/{event_id}/guests", {"guest_id": str(pat), "run": "1", "from": "event"})
    assert response.status_code == 200, page(response)
    assert "Change Pat's dietary needs" not in page(admin.get(f"/events/{event_id}"))
    refused = submit(admin, needs_path(event_id, pat), {"needs": [str(tags["Vegan"])], "run": "1"})
    assert refused.status_code == 409 and "A guest with Slack changes their own dietary needs" in page(refused)
    assert not [a for a in rows(migrated, AuditRow) if a.action == "guest.updated"]


def test_a_change_from_an_earlier_run_of_the_call_is_refused(
    admin: TestClient, provider: FakeProvider, migrated: Settings
) -> None:
    tags = tag_ids(migrated)
    event_id = start(admin)
    sign_in_as(admin, provider, SAM)
    guest_id = invite_jo(admin, event_id)
    refused = submit(admin, needs_path(event_id, guest_id), {"needs": [str(tags["Vegan"])], "run": "2"})
    assert refused.status_code == 409 and "can&#39;t happen anymore" in refused.text, page(refused)
    assert jo(migrated).dietary_needs == []


def test_a_guest_no_longer_invited_is_not_found(admin: TestClient, provider: FakeProvider, migrated: Settings) -> None:
    tags = tag_ids(migrated)
    event_id = start(admin)
    sign_in_as(admin, provider, SAM)
    guest_id = invite_jo(admin, event_id)
    removed = submit(admin, f"/events/{event_id}/guests/{guest_id}/remove", {"run": "1", "from": "event"})
    assert removed.status_code in (200, 303), page(removed)
    refused = submit(admin, needs_path(event_id, guest_id), {"needs": [str(tags["Vegan"])], "run": "1"})
    assert refused.status_code == 404 and "No such guest" in refused.text, page(refused)
    assert jo(migrated).dietary_needs == []
