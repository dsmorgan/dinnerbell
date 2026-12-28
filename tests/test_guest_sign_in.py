# SPDX-License-Identifier: AGPL-3.0-or-later
"""Guests sign in with a code (#437): an admin makes the code on Admin > Members, with the same
rules as a member's; a guest removed, promoted, or otherwise changed in role after it was made
can't use it; the guest's session is limited like a Slack-signed-in guest's; and their page has
**Turn on notifications** and their **Devices** while the web app is on."""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from dinnerbell.config import Settings
from dinnerbell.db.models import MemberRow, SessionRow, SignInCodeRow
from tests.conftest import csrf_from, invite, page, sign_in
from tests.support.fake_oidc import FakeProvider
from tests.support.web import add_item, submit
from tests.test_admin import sign_in_as
from tests.test_auth_flow import member, rows
from tests.test_guests_web import refused_everywhere_else
from tests.test_sign_in_codes import DIDNT_WORK, IPHONE, MAC_CHROME, admin_code, audits, device, issued, redeem
from tests.test_web_app import switch

SAM = ("subject-sam", "sam@example.com")


@pytest.fixture
def admin(client: TestClient, provider: FakeProvider) -> TestClient:
    sign_in(client, provider)
    add_item(client, "Siam Garden", cuisines="Thai")
    switch(client, True)
    return client


def add_guest(client: TestClient, name: str) -> int:
    assert submit(client, "/admin/guests", {"display_name": name}).status_code == 303
    return int(re.findall(r'id="guest-(\d+)"', client.get("/admin/members").text)[-1])


def start(client: TestClient, day: str = "2026-10-22", slot: str = "dinner") -> int:
    response = submit(client, "/events", {"slot": slot, "day": day})
    assert response.status_code == 303, page(response)
    return int(response.headers["location"].rsplit("/", 1)[1])


def guest_row(client: TestClient, guest_id: int) -> str:
    html = client.get("/admin/members").text
    match = re.search(rf'<li class="member[^"]*" id="guest-{guest_id}">(.*?)</li>\s*(?:<li|</ul>)', html, re.S)
    assert match, "no guest row"
    return match.group(1)


def sessions_of(settings: Settings, member_id: int) -> list[SessionRow]:
    return [s for s in rows(settings, SessionRow) if s.member_id == member_id]


def refused(phone: TestClient, code: str) -> None:
    """Both steps refuse ``code`` with the one message every failure has."""
    for path in ("/auth/code", "/auth/code/continue"):
        response = phone.post(path, data={"code": code})
        assert response.status_code == 400 and DIDNT_WORK in page(response), path


# Making and using a guest's code -----------------------------------------------------------------


def test_an_admin_makes_a_code_for_an_active_guest_and_it_signs_them_in(admin: TestClient, migrated: Settings) -> None:
    jo = add_guest(admin, "Jo")
    row = guest_row(admin, jo)
    assert f"/admin/members/{jo}/sign-in-code" in row and f"/admin/members/{jo}/sign-out" in row
    made = submit(admin, f"/admin/members/{jo}/sign-in-code")
    assert made.status_code == 200 and "Sign-in code for Jo" in page(made)
    code = issued(made.text)
    assert code not in admin.get("/admin/members").text  # shown once, on the response that made it
    (stored,) = rows(migrated, SignInCodeRow)
    assert stored.member_id == jo and code.replace("-", "") not in stored.code_hash
    phone = device(admin)
    shown = phone.post("/auth/code", data={"code": code})
    assert shown.status_code == 200 and "You're signing in as" in page(shown) and "Jo" in page(shown)
    redeem_second = phone.post("/auth/code/continue", data={"code": code})
    assert redeem_second.status_code == 303
    assert len(sessions_of(migrated, jo)) == 1
    assert [a.target for a in audits(migrated, "member.signed_in_with_code")] == [f"member:{jo}"]
    today = page(phone.get("/"))
    assert "No invitations right now" in today and ">Settings</a>" in today and "Catalog" not in today
    refused(device(admin), code)  # used once


def test_a_new_guest_code_replaces_the_old_one(admin: TestClient, migrated: Settings) -> None:
    jo = add_guest(admin, "Jo")
    first = admin_code(admin, jo)
    second = admin_code(admin, jo)
    assert len(rows(migrated, SignInCodeRow)) == 1
    refused(device(admin), first)
    redeem(device(admin), second)


def test_only_an_admin_makes_a_guests_code_and_a_guest_never_makes_their_own(
    admin: TestClient, provider: FakeProvider, migrated: Settings
) -> None:
    jo = add_guest(admin, "Jo")
    phone = redeem(device(admin), admin_code(admin, jo))
    assert submit(phone, "/preferences/sign-in-code").status_code == 403
    assert submit(phone, f"/admin/members/{jo}/sign-in-code").status_code == 403
    assert "sign-in-code" not in page(phone.get("/me"))
    assert invite(admin, SAM[1], "Sam").status_code == 303
    sign_in_as(admin, provider, *SAM)
    assert submit(admin, f"/admin/members/{jo}/sign-in-code").status_code == 403
    assert [c.used_at is not None for c in rows(migrated, SignInCodeRow)] == [True]  # only the used one


@pytest.mark.parametrize("change", ["removed", "promoted", "made a guest", "member made admin"])
def test_a_code_fails_like_any_bad_code_after_its_holder_is_removed_or_changes_role(
    admin: TestClient, migrated: Settings, change: str
) -> None:
    """Removed, promoted, or changed in role after the code was made: both steps say only "That
    code didn't work", and nobody is signed in (#437)."""
    jo = add_guest(admin, "Jo")
    if change in ("removed", "promoted"):
        holder, code = jo, admin_code(admin, jo)
        if change == "removed":
            assert submit(admin, f"/admin/guests/{jo}/remove").status_code == 303
        else:
            done = submit(admin, f"/admin/guests/{jo}/promote", {"role": "member", "email": "jo@example.com"})
            assert done.status_code == 303, page(done)
    else:
        assert invite(admin, SAM[1], "Sam").status_code == 303
        holder = int(member(migrated, SAM[1]).id)
        code = admin_code(admin, holder)
        if change == "member made admin":
            fields = {"display_name": "Sam", "email": SAM[1], "role": "admin"}
            assert submit(admin, f"/admin/members/{holder}", fields).status_code == 303
        else:  # no page does this; any path that did, without deleting the code, still can't sign them in
            engine = create_engine(migrated.sync_database_url)
            try:
                with engine.begin() as c:
                    c.execute(text("UPDATE member SET role = 'guest', email = NULL WHERE id = :i"), {"i": holder})
            finally:
                engine.dispose()
    refused(device(admin), code)
    assert sessions_of(migrated, holder) == []
    assert audits(migrated, "member.signed_in_with_code") == []
    (row,) = [m for m in rows(migrated, MemberRow) if m.id == holder]
    assert row.signed_in_with_code_at is None  # a refused code earns no badges (#440)


def test_removing_a_guest_signs_them_out_and_deletes_their_code(admin: TestClient, migrated: Settings) -> None:
    jo = add_guest(admin, "Jo")
    redeem(device(admin), admin_code(admin, jo))
    admin_code(admin, jo)
    assert submit(admin, f"/admin/guests/{jo}/remove").status_code == 303
    assert sessions_of(migrated, jo) == [] and rows(migrated, SignInCodeRow) == []
    assert "sign-in-code" not in guest_row(admin, jo)


def test_an_admin_signs_a_guest_out_everywhere(admin: TestClient, migrated: Settings) -> None:
    jo = add_guest(admin, "Jo")
    phone = redeem(device(admin), admin_code(admin, jo))
    redeem(device(admin, MAC_CHROME), admin_code(admin, jo))
    admin_code(admin, jo)  # unused
    response = submit(admin, f"/admin/members/{jo}/sign-out")
    assert response.headers["location"] == f"/admin/members?notice=signed_out#guest-{jo}"
    assert sessions_of(migrated, jo) == [] and rows(migrated, SignInCodeRow) == []
    assert phone.get("/me").status_code in {303, 401}  # signed out
    (done,) = audits(migrated, "member.signed_out_everywhere")
    assert done.payload == {"sessions": 2, "codes": 1}


def test_while_off_a_guest_row_has_no_code_but_keeps_sign_out_everywhere(admin: TestClient) -> None:
    jo = add_guest(admin, "Jo")
    switch(admin, False)
    row = guest_row(admin, jo)
    assert "sign-in-code" not in row and f"/admin/members/{jo}/sign-out" in row
    assert submit(admin, f"/admin/members/{jo}/sign-in-code").status_code == 404


# The guest's session ------------------------------------------------------------------------------


def test_a_guest_signed_in_with_a_code_sees_only_their_invitations(admin: TestClient, migrated: Settings) -> None:
    mine = start(admin)
    other = start(admin, slot="lunch")
    jo = add_guest(admin, "Jo")
    assert submit(admin, f"/events/{mine}/guests", {"guest_id": str(jo), "run": "1"}).status_code == 303
    phone = redeem(device(admin), admin_code(admin, jo))
    today = page(phone.get("/"))
    assert f"/events/{mine}" in today and f"/events/{other}" not in today
    assert phone.get(f"/events/{mine}").status_code == 200
    for path in (f"/events/{other}", f"/events/{other}/card"):
        assert phone.get(path).status_code == 404, path
    assert submit(phone, f"/events/{other}/respond", {"status": "in", "run": "1"}).status_code == 404
    # A guest without Slack answers and offers roles themselves; their inviter still can too.
    assert submit(phone, f"/events/{mine}/offer", {"role": "pickup", "offered": "1", "run": "1"}).status_code == 303
    assert submit(phone, f"/events/{mine}/respond", {"status": "out", "run": "1"}).status_code == 303


def test_a_guest_signed_in_with_a_code_is_refused_on_every_member_route(admin: TestClient, migrated: Settings) -> None:
    """The same table as a Slack-signed-in guest's (``test_guests_web``): the assistant, Preferences,
    the catalog, and every other member or admin page refuse them."""
    event_id = start(admin)
    jo = add_guest(admin, "Jo")
    phone = redeem(device(admin), admin_code(admin, jo))
    refused_everywhere_else(phone, event_id, migrated)
    assert phone.get("/assistant").status_code == 403


# Notifications and devices on the guest's page ---------------------------------------------------


def test_a_guests_page_offers_notifications_and_lists_their_devices(admin: TestClient, migrated: Settings) -> None:
    jo = add_guest(admin, "Jo")
    phone = redeem(device(admin), admin_code(admin, jo))
    laptop = redeem(device(admin, MAC_CHROME), admin_code(admin, jo))
    html = page(phone.get("/me"))
    assert "a change of place or meal time" in html  # #519
    assert 'id="notifications"' in html and 'id="push-on"' in html and 'name="dinnerbell-push-key"' in html
    assert "iPhone · Safari" in html and "Mac · Chrome" in html and "This device" in html
    assert "/preferences" not in re.sub(r'<p class="small" id="push-slack".*?</p>', "", html, flags=re.S)
    assert 'id="push-slack" hidden' in html  # a guest has no Slack choice to point to
    (laptop_session,) = [s for s in sessions_of(migrated, jo) if s.device == "Mac · Chrome"]
    signed_out = phone.post(f"/me/devices/{laptop_session.public_id}/sign-out", data={"csrf_token": csrf_from(phone)})
    assert signed_out.headers["location"] == "/me?saved=signed_out#devices"
    assert "That device is signed out." in page(phone.get("/me?saved=signed_out"))
    assert laptop.get("/me").status_code in {303, 401}
    (mine,) = sessions_of(migrated, jo)
    here = phone.post(f"/me/devices/{mine.public_id}/sign-out", data={"csrf_token": csrf_from(phone)})
    assert here.headers["location"] == "/" and "Max-Age=0" in here.headers["set-cookie"]
    assert sessions_of(migrated, jo) == []


def test_a_refused_save_of_needs_still_lists_their_devices(admin: TestClient) -> None:
    jo = add_guest(admin, "Jo")
    phone = redeem(device(admin), admin_code(admin, jo))
    refused = phone.post("/me", data={"csrf_token": csrf_from(phone), "needs": ["99999"]})
    assert refused.status_code == 400 and 'id="devices"' in refused.text and "This device" in refused.text


def test_a_guest_cant_sign_out_someone_elses_device(admin: TestClient, migrated: Settings) -> None:
    jo = add_guest(admin, "Jo")
    phone = redeem(device(admin), admin_code(admin, jo))
    (admins,) = [s for s in rows(migrated, SessionRow) if s.member_id != jo]
    gone = phone.post(f"/me/devices/{admins.public_id}/sign-out", data={"csrf_token": csrf_from(phone)})
    assert gone.status_code == 404 and len(rows(migrated, SessionRow)) == 2


def test_while_off_a_guests_page_has_neither(admin: TestClient) -> None:
    jo = add_guest(admin, "Jo")
    phone = redeem(device(admin), admin_code(admin, jo))
    switch(admin, False)
    html = page(phone.get("/me"))
    assert 'id="notifications"' not in html and 'id="devices"' not in html and "dinnerbell-push-key" not in html


def test_a_signed_in_guest_turns_notifications_on_and_off(admin: TestClient, migrated: Settings) -> None:
    from dinnerbell.db.models import PushSubscriptionRow
    from tests.test_push_domain import AUTH, P256DH

    jo = add_guest(admin, "Jo")
    phone = redeem(device(admin), admin_code(admin, jo))
    fields = {"endpoint": "https://fcm.googleapis.com/fcm/send/jo-1", "p256dh": P256DH, "auth": AUTH}
    on = phone.post("/app/notifications", data=fields, headers={"X-CSRF-Token": csrf_from(phone)})
    assert on.status_code == 204
    assert [s.member_id for s in rows(migrated, PushSubscriptionRow)] == [jo]
    off = phone.post(
        "/app/notifications/off", data={"endpoint": fields["endpoint"]}, headers={"X-CSRF-Token": csrf_from(phone)}
    )
    assert off.status_code == 204 and rows(migrated, PushSubscriptionRow) == []
    assert "dinnerbell-push-key" in page(phone.get("/app"))


def test_a_guest_member_row_stays_a_guest(migrated: Settings, admin: TestClient) -> None:
    """Signing in with a code changes nothing about who they are: still a guest."""
    jo = add_guest(admin, "Jo")
    redeem(device(admin, IPHONE), admin_code(admin, jo))
    (row,) = [m for m in rows(migrated, MemberRow) if m.id == jo]
    assert row.role == "guest" and row.code_signed_in_at is not None
