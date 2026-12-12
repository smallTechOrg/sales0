"""SMA-214: "Connected on LinkedIn" is a checkbox per person; a logged LinkedIn DM suggests it and a person confirms; a
connection request or an InMail alone suggests nothing; "Connections added" counts the checkbox, once per person."""

from __future__ import annotations

from datetime import timedelta
from html import unescape

from fastapi.testclient import TestClient

from sales0.clock import local_today
from sales0.config import get_settings
from sales0.db.engine import session_scope
from sales0.db.models import Contact, Prospect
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
