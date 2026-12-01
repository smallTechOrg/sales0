"""Map a verified Zer0 sign-in to a sales0 team member (contract B, docs/zer0-identity.md).

Team members ARE sales0's users, and everything personal hangs off ``team_members.id`` (the per-person Gmail
connection, owned companies, assigned follow-ups, sent e-mails). So a Zer0 sign-in resolves to a member:

1. the member already linked to this Zer0 user (``zer0_tenant``, ``zer0_sub``), else
2. the member with the same (verified) e-mail address - an existing person keeps their Gmail connection and data -
   which is then linked, else
3. a new member, created on first sign-in (Zer0 already decided this person may use sales0).

The sales0 role follows Zer0 at every sign-in: Zer0 ``admin`` = sales0 admin, ``editor`` / ``viewer`` = member (a viewer's
session is also read-only, see ``web/auth.py``). The last active admin is never demoted (the app would have none).
A member deactivated in sales0 stays out even with a Zer0 role.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from sales0.db.models import TeamMember
from sales0.errors import DomainError
from sales0.integrations.zer0 import Identity
from sales0.logging import get_logger
from sales0.services._common import now_or
from sales0.services.team import members as members_service

log = get_logger("sales0.team.zer0")


def member_for_identity(db: Session, identity: Identity, *, now: datetime | None = None) -> TeamMember:
    role = identity.role
    if role is None:
        raise DomainError("zer0_no_access", f"You don't have access to sales0 in {identity.tenant}. Ask a Zer0 admin.", 403)
    email = members_service.normalise_email(identity.email)
    if not email or "@" not in email or len(email) > 254 or identity.email_verified is False:
        raise DomainError("zer0_email", "Zer0 did not send a verified e-mail address for you, so sales0 cannot sign you in.", 403)

    member = db.execute(
        select(TeamMember).where(TeamMember.zer0_tenant == identity.tenant, TeamMember.zer0_sub == identity.sub)
    ).scalar_one_or_none()
    created = False
    if member is None:
        member = members_service.get_member_by_email(db, email)
        if member is not None and member.zer0_sub and (member.zer0_tenant, member.zer0_sub) != (identity.tenant, identity.sub):
            log.warning("zer0_link_conflict", member_id=member.id, sub=identity.sub, tenant=identity.tenant)
            raise DomainError(
                "zer0_conflict", "Your e-mail address is linked to a different Zer0 account in sales0. Ask a sales0 admin.", 409
            )
    elif member.email != email and members_service.get_member_by_email(db, email) is None:
        log.info("zer0_email_updated", member_id=member.id)
        member.email = email  # the Zer0 user's verified address changed; their sales0 data stays with them

    wanted = "admin" if role == "admin" else "member"
    if member is None:
        name = " ".join((identity.name or email.split("@", 1)[0]).split())[:80] or email[:80]
        member = TeamMember(name=name, email=email, role=wanted, active=True)
        db.add(member)
        db.flush()
        created = True
    elif not member.active:
        raise DomainError("account_inactive", "Your sales0 account is deactivated. Ask a sales0 admin to reactivate it.", 403)

    member.zer0_tenant, member.zer0_sub = identity.tenant, identity.sub
    if member.role != wanted:
        try:
            members_service.set_role(db, member.id, wanted)
        except DomainError:
            log.warning("zer0_role_kept_last_admin", member_id=member.id, zer0_role=role)
    member.last_login_at = now_or(now)
    db.flush()
    log.info("zer0_member_resolved", member_id=member.id, created=created, sub=identity.sub, tenant=identity.tenant, role=role)
    return member


def existing_member_for_identity(db: Session, identity: Identity) -> TeamMember:
    """The team member a verified Zer0 identity acts as, for MCP writes. Same matching as ``member_for_identity`` (the
    linked member, else the member with the same verified e-mail) but READ-ONLY: nothing is created, linked or changed.
    A person with no (active) sales0 member is refused: they sign in to sales0 once first."""
    member = db.execute(
        select(TeamMember).where(TeamMember.zer0_tenant == identity.tenant, TeamMember.zer0_sub == identity.sub)
    ).scalar_one_or_none()
    if member is None:
        email = members_service.normalise_email(identity.email or "")
        if email and "@" in email and identity.email_verified is not False:
            member = members_service.get_member_by_email(db, email)
        if member is not None and member.zer0_sub and (member.zer0_tenant, member.zer0_sub) != (identity.tenant, identity.sub):
            raise DomainError(
                "zer0_conflict", "Your e-mail address is linked to a different Zer0 account in sales0. Ask a sales0 admin.", 409
            )
    if member is None:
        raise DomainError("zer0_no_member", "You are not a sales0 team member yet, so sales0 cannot record changes in your "
                          "name. Sign in to sales0 once (or ask a sales0 admin to add you), then try again.", 403)
    if not member.active:
        raise DomainError("account_inactive", "Your sales0 account is deactivated. Ask a sales0 admin to reactivate it.", 403)
    return member
