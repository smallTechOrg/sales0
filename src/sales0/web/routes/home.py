"""SMA-97: GET /home - the Inbox: what needs you today (reviews, your follow-ups due, enquiries to review, insights)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.orm import Session

from sales0.db.engine import get_db
from sales0.db.models import TeamMember
from sales0.services import home
from sales0.web.acting import get_acting_member_optional
from sales0.web.context import render_page
from sales0.web.offering_filter import current_offering_id

router = APIRouter()


@router.get("/home", response_class=HTMLResponse)
def home_page(request: Request, everyone: str = "", db: Session = Depends(get_db),
              member: TeamMember | None = Depends(get_acting_member_optional)) -> Response:  # fmt: skip
    show_all = everyone.strip() in ("1", "true", "on")
    view = home.build(db, member=None if show_all else member, offering_id=current_offering_id(request, db))
    return render_page(request, db, "home/page.html", {"home": view, "everyone": show_all, "me": member,
                                                       "stuck_days": home.STUCK_DAYS})  # fmt: skip
