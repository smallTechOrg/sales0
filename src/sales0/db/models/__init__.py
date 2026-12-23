"""ORM models (Alembic autogenerate target): one module per aggregate (see spec/data.md).

Every model is re-exported here; importing this package registers all tables on
``sales0.db.base.metadata``.
"""

from __future__ import annotations

from sales0.db.models import enums, enums_crm
from sales0.db.models.ai_provider import AiProviderConfig
from sales0.db.models.analytics import ActivityEvent, MailTouch, NoteReading, StageEvent
from sales0.db.models.meetings import Meeting, MeetingPerson
from sales0.db.models.member_log import MemberLog
from sales0.db.models.contacts import (
    Contact,
    ContactDistinctPair,
    ContactEmail,
    ContactLink,
    ContactLinkedInConnection,
    ContactPhone,
    ContactTag,
    Tag,
)
from sales0.db.models.crm import Characteristic, Client, Company, EntityCharacteristic, Flag, FollowUp, Lead, Prospect
from sales0.db.models._types import UTCDateTime
from sales0.db.models.criteria import TriageCriteriaSet, TriageCriterion
from sales0.db.models.decisions import TriageDecision
from sales0.db.models.engage import CompanyOffering, FollowUpNote, TextSetting
from sales0.db.models.enquiries import Enquiry, EnquiryKeywordHit, EnquirySource
from sales0.db.models.history import StatusHistory
from sales0.db.models.keywords import Keyword
from sales0.db.models.linkedin import LINKEDIN_SESSION_ID, LinkedInAccount, LinkedInSession
from sales0.db.models.llm_calls import LlmCall
from sales0.db.models.meta import AppMeta
from sales0.db.models.offerings import Offering, OfferingGroup
from sales0.db.models.profiles import LinkedinProfile
from sales0.db.models.metrics import ManualMetric
from sales0.db.models.ops import Digest, ScheduledJob, Suggestion
from sales0.db.models.outreach import CompanyBrief, Deck, MessageTemplate, OutreachEvent, OutreachMessage
from sales0.db.models.research import ProspectDoc, ProspectNote, WorkerTask
from sales0.db.models.replies import OutreachReply, ReplyPollState, Suppression
from sales0.db.models.registries import ChannelGroup, Competitor, CompetitorMention, ImportBatch
from sales0.db.models.runs import ScrapeRun, ScrapeRunKeyword, WatchRun
from sales0.db.models.scraper0 import Scraper0RunState
from sales0.db.models.seen_posts import SeenPost
from sales0.db.models.sheetdata import SheetMetric, SheetMetricWeek, SheetSource
from sales0.db.models.team import MemberSession, TeamMember
from sales0.db.models.sheet_sync import SheetSyncState
from sales0.db.models.timeline import TimelineEvent
from sales0.db.models.workers import Worker

__all__ = [
    "Meeting",
    "MeetingPerson",
    "ActivityEvent",
    "MailTouch",
    "NoteReading",
    "StageEvent",
    "ContactDistinctPair",
    "ContactLinkedInConnection",
    "MemberLog",
    "AiProviderConfig",
    "CompanyOffering",
    "FollowUpNote",
    "TextSetting",
    "ProspectDoc",
    "ProspectNote",
    "WorkerTask",
    "Worker",
    "LINKEDIN_SESSION_ID",
    "ChannelGroup",
    "Characteristic",
    "EntityCharacteristic",
    "Client",
    "Company",
    "Competitor",
    "CompetitorMention",
    "Contact",
    "ContactEmail",
    "ContactLink",
    "ContactPhone",
    "ContactTag",
    "Flag",
    "FollowUp",
    "ImportBatch",
    "Lead",
    "Prospect",
    "SheetMetric",
    "SheetMetricWeek",
    "SheetSource",
    "Tag",
    "TimelineEvent",
    "enums_crm",
    "AppMeta",
    "CompanyBrief",
    "Deck",
    "Digest",
    "Enquiry",
    "EnquiryKeywordHit",
    "EnquirySource",
    "MemberSession",
    "Keyword",
    "LinkedInAccount",
    "LinkedInSession",
    "LinkedinProfile",
    "LlmCall",
    "MessageTemplate",
    "Offering",
    "OfferingGroup",
    "OutreachEvent",
    "OutreachMessage",
    "ManualMetric",
    "ScheduledJob",
    "OutreachReply",
    "ReplyPollState",
    "ScrapeRun",
    "ScrapeRunKeyword",
    "Scraper0RunState",
    "SeenPost",
    "SheetSyncState",
    "StatusHistory",
    "Suggestion",
    "Suppression",
    "TeamMember",
    "TriageCriteriaSet",
    "TriageCriterion",
    "TriageDecision",
    "UTCDateTime",
    "WatchRun",
    "enums",
]

# q17: keeps companies.stage / sub_status / off_ramp current on every flush
from sales0.db import company_projection as _company_projection  # noqa: E402,F401
