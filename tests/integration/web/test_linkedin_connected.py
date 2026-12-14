"""SMA-214: "Connected on LinkedIn" is a checkbox per person; a logged LinkedIn DM suggests it and a person confirms; a
connection request or an InMail alone suggests nothing; "Connections added" counts the checkbox, once per person."""

from __future__ import annotations

from datetime import timedelta
from html import unescape

from fastapi.testclient import TestClient

from sales0.clock import local_today
from sales0.config import get_settings
from sales0.db.engine import session_scope
from sales0.db.models import Contact, ContactLinkedInConnection, Prospect, TeamMember
from sales0.services.activity import secondary
from sales0.services.crm import contacts, followup_log, linkedin_connect, prospects


def test_dm_words() -> None:
    assert linkedin_connect.is_dm("DMed him on LinkedIn about the workshop")
    assert linkedin_connect.is_dm("Messaged Priya on LinkedIn")
    assert not linkedin_connect.is_dm("Sent a connection request")
    assert not linkedin_connect.is_dm("Sent an InMail message")
    assert not linkedin_connect.is_dm("Invited to connect")


def test_checkbox_suggestion_and_weekly_count(client: TestClient) -> None:
    today = local_today(get_settings().tz)
    with session_scope() as db:
        p = prospects.create_manual(db, name="Northwind Learning", company="Northwind Learning")
        cid = db.get(Prospect, p.id).company_id
        arjun, _ = contacts.upsert_row(db, full_name="Arjun Mehta", email="arjun@northwind.example", company_id=cid)
        priya, _ = contacts.upsert_row(db, full_name="Priya Shah", email="priya@northwind.example", company_id=cid)
        followup_log.add_note(db, None, p.id, "Messaged Arjun on LinkedIn about pricing", how="linkedin", contact_id=arjun.id,
                              happened_on=today - timedelta(days=1))
        followup_log.add_note(db, None, p.id, "Sent Priya a connection request", how="linkedin", contact_id=priya.id, happened_on=today)
        arjun_id, priya_id = arjun.id, priya.id

    page = unescape(client.get(f"/companies/{cid}").text)
    assert f'data-li-connected="{arjun_id}"' in page and f'data-li-connected="{priya_id}"' in page
    assert f'id="li-suggest-{arjun_id}"' in page and "Suggested: connected on LinkedIn" in page
    assert f'id="li-suggest-{priya_id}"' not in page  # a request alone is not a connection

    r = client.post(f"/companies/{cid}/people/{arjun_id}/linkedin", data={"decision": "connect"}, follow_redirects=False)
    assert r.status_code == 303
    r = client.post(f"/companies/{cid}/people/{priya_id}/linkedin", data={"connected": "1"}, follow_redirects=False)
    assert r.status_code == 303
    with session_scope() as db:
        a, b = db.get(Contact, arjun_id), db.get(Contact, priya_id)
        assert a.linkedin_connected and a.linkedin_connected_at and a.linkedin_suggested_on is None
        assert b.linkedin_connected
        rows = {row.key: row for row in secondary.build(db).rows}
        assert sum(rows["li_connections_added"].counts) == 2 and "Connected on LinkedIn" in rows["li_connections_added"].source

    page = unescape(client.get(f"/companies/{cid}").text)
    assert f'id="li-suggest-{arjun_id}"' not in page

    client.post(f"/companies/{cid}/people/{priya_id}/linkedin", data={}, follow_redirects=False)  # unticked
    with session_scope() as db:
        assert not db.get(Contact, priya_id).linkedin_connected and db.get(Contact, priya_id).linkedin_connected_at is None
        followup_log.add_note(db, None, p.id, "Chatted with Priya on LinkedIn",
                              how="linkedin", contact_id=priya_id, happened_on=today)
    page = unescape(client.get(f"/companies/{cid}").text)
    assert f'id="li-suggest-{priya_id}"' in page
    client.post(f"/companies/{cid}/people/{priya_id}/linkedin", data={"decision": "dismiss"}, follow_redirects=False)
    page = unescape(client.get(f"/companies/{cid}").text)
    assert f'id="li-suggest-{priya_id}"' not in page  # dismissed: not suggested again


def test_several_teammates_can_be_connected_and_each_shows(client: TestClient) -> None:
    """SMA-208 / 222: the icon records the acting teammate's connection; every connected teammate shows as an initial
    bubble (name and date on hover); a merge keeps them; each teammate's connection counts in "Connections added"."""
    with session_scope() as db:
        p = prospects.create_manual(db, name="Kestrel Systems", company="Kestrel Systems")
        cid = db.get(Prospect, p.id).company_id
        ravi, _ = contacts.upsert_row(db, full_name="Ravi Kumar", email="ravi@kestrel.example", company_id=cid)
        sai, meera = TeamMember(name="Sai Prasad", email="sai@team.example"), TeamMember(name="Meera", email="meera@team.example")
        db.add_all([sai, meera])
        db.flush()
        rid, sai_id, meera_id = ravi.id, sai.id, meera.id

    for mid in (sai_id, meera_id):
        client.post("/team/acting", data={"member_id": str(mid), "next": f"/companies/{cid}"}, follow_redirects=False)
        r = client.post(f"/companies/{cid}/people/{rid}/linkedin", data={"connected": "1"}, follow_redirects=False)
        assert r.status_code == 303
    page = unescape(client.get(f"/companies/{cid}").text)
    assert 'class="li-connected is-connected"' in page and f'data-li-team="{rid}"' in page
    assert ">SP<" in page and ">M<" in page and "Sai Prasad · connected since" in page and "Meera · connected since" in page
    assert f'data-li-connected="{rid}" checked' in page  # Meera (acting) is connected
    with session_scope() as db:
        assert db.get(Contact, rid).linkedin_connected
        rows = {row.key: row for row in secondary.build(db).rows}
        assert sum(rows["li_connections_added"].counts) == 2  # two teammates, two connections

    # Meera removes hers: Sai's stays
    client.post(f"/companies/{cid}/people/{rid}/linkedin", data={}, follow_redirects=False)
    page = unescape(client.get(f"/companies/{cid}").text)
    assert ">SP<" in page and "Meera · connected since" not in page and f'data-li-connected="{rid}" checked' not in page
    with session_scope() as db:
        assert db.get(Contact, rid).linkedin_connected
        # a duplicate of Ravi that Meera is connected with: the merge keeps both teammates
        dup, _ = contacts.upsert_row(db, full_name="Ravi K", email="ravi.k@kestrel.example", company_id=cid)
        linkedin_connect.set_connected(db, dup.id, True, member_id=meera_id)
        linkedin_connect.set_connected(db, dup.id, True, member_id=sai_id)
        contacts.merge(db, rid, dup.id)
        got = sorted(m for (m,) in db.execute(
            ContactLinkedInConnection.__table__.select().with_only_columns(ContactLinkedInConnection.member_id)
            .where(ContactLinkedInConnection.contact_id == rid)))
        assert got == sorted([sai_id, meera_id])
