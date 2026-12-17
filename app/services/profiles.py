"""Caller profiles and multi-call sessions: memory across phone calls.

Two tables, one store:

- ``CallerProfile``: one row per phone number -- name, relationship, language,
  facts and topics learned so far, and what the last call was about. It is
  created the first time a number is seen, so a stranger becomes known.
- ``CallSession``: a thread of related calls (order food -> ask about the
  delivery -> say you have arrived). Sessions expire, so a week-old errand
  does not leak into a new conversation.

AX writes both itself through the ``remember`` Live API tool while it talks;
the call's transcript digest is also saved at hangup, so continuity works even
when the model does not call the tool.

Direction matters: an outbound call is *given* a purpose. An inbound call has
none -- the person calling is the one who knows why -- so inbound call info
carries their profile and history, never an invented intent.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.config import Settings
from app.core.ids import ensure_utc, new_id, now
from app.domain.models import Call, CallerProfile, CallSession
from app.domain.policies import normalize_number

# What travels to the media server as query parameters and ends up in
# build_call_prompt(). Kept in one place so both processes agree.
CALL_INFO_KEYS = (
    "intent",
    "context",
    "direction",
    "name",
    "relationship",
    "language",
    "instructions",
    "profile",
    "session",
    "number",
    "session_id",
)

_NOTES_LIMIT = 4000


@dataclass(slots=True)
class CallBrief:
    """One call's facts, ready for the prompt, plus the rows they came from."""

    info: dict[str, str] = field(default_factory=dict)
    profile_id: str = ""
    session_id: str = ""


def _clean_number(number: str) -> str:
    try:
        return normalize_number(number)
    except Exception:  # noqa: BLE001 - a stored number is not re-validated
        return (number or "").strip()


def _append(existing: str | None, line: str, limit: int = _NOTES_LIMIT) -> str:
    """Append a line, keeping the newest ones when the text outgrows ``limit``."""
    lines = (existing.splitlines() if existing else []) + [line]
    text = "\n".join(lines)
    while len(text) > limit and len(lines) > 1:
        lines.pop(0)
        text = "\n".join(lines)
    return text


def _stamp() -> str:
    return now().strftime("%Y-%m-%d %H:%M")


def profile_background(profile: CallerProfile) -> str:
    """What is known about this person, as prompt text ("" when nothing is)."""
    parts: list[str] = []
    if profile.call_count:
        parts.append(f"You have spoken with them {profile.call_count} time(s) before.")
    if profile.topics:
        parts.append("Things they usually talk about: " + ", ".join(profile.topics))
    if profile.summary:
        parts.append("What you talked about last time:\n" + profile.summary)
    if profile.notes:
        parts.append("What you know about them:\n" + profile.notes)
    return "\n\n".join(parts)


def session_background(thread: CallSession) -> str:
    """The thread so far, as prompt text: what to continue, not re-ask."""
    parts = [f"This call is part of an ongoing thread: {thread.subject}."]
    if thread.intent:
        parts.append(f"The thread is about: {thread.intent}")
    if thread.summary:
        parts.append("What has happened so far in this thread:\n" + thread.summary)
    parts.append(
        "Pick the thread up where it stopped: do not ask again for anything already above."
    )
    return "\n\n".join(parts)


class ProfileStore:
    """Read/write access to caller profiles and call sessions."""

    def __init__(self, settings: Settings, session_factory) -> None:
        self.settings = settings
        self.session_factory = session_factory

    # -- profiles ---------------------------------------------------------

    async def ensure_profile(self, number: str) -> CallerProfile | None:
        """The number's profile, creating it on first contact."""
        cleaned = _clean_number(number)
        if not cleaned:
            return None
        async with self.session_factory() as session:
            row = await self._select_profile(session, cleaned)
            if row is not None:
                return row
            row = CallerProfile(
                id=new_id("prof"),
                number=cleaned,
                topics=[],
                call_count=0,
                first_seen_at=now(),
                last_seen_at=now(),
                created_at=now(),
                updated_at=now(),
            )
            session.add(row)
            try:
                await session.commit()
            except IntegrityError:
                # Two calls for a new number at once: the other one won.
                await session.rollback()
                row = await self._select_profile(session, cleaned)
            return row

    async def find_profile(self, number: str) -> CallerProfile | None:
        cleaned = _clean_number(number)
        if not cleaned:
            return None
        async with self.session_factory() as session:
            return await self._select_profile(session, cleaned)

    @staticmethod
    async def _select_profile(session, cleaned: str) -> CallerProfile | None:
        result = await session.execute(
            select(CallerProfile).where(CallerProfile.number == cleaned)
        )
        return result.scalar_one_or_none()

    async def update_profile(self, number: str, **fields) -> CallerProfile | None:
        """Operator edit (name, relationship, language, notes, topics)."""
        row = await self.ensure_profile(number)
        if row is None:
            return None
        async with self.session_factory() as session:
            stored = await session.get(CallerProfile, row.id)
            if stored is None:
                return None
            for key, value in fields.items():
                if value is not None:
                    setattr(stored, key, value)
            stored.updated_at = now()
            await session.commit()
            return stored

    async def remember(
        self,
        number: str,
        *,
        name: str = "",
        relationship: str = "",
        language: str = "",
        fact: str = "",
        topic: str = "",
        session_note: str = "",
        session_id: str = "",
    ) -> CallerProfile | None:
        """Save what AX just learned, from the ``remember`` tool.

        Every field is optional: the model sends only what it heard. A fact
        is appended (never overwritten), and a session note lands on the
        thread when the call belongs to one.
        """
        row = await self.ensure_profile(number)
        if row is None:
            return None
        async with self.session_factory() as session:
            stored = await session.get(CallerProfile, row.id)
            if stored is None:
                return None
            if name.strip():
                stored.name = name.strip()[:120]
            if relationship.strip():
                stored.relationship = relationship.strip()[:120]
            if language.strip():
                stored.language = language.strip()[:120]
            if fact.strip():
                stored.notes = _append(stored.notes, f"- {fact.strip()}")
            if topic.strip():
                topics = list(stored.topics or [])
                if topic.strip().lower() not in {t.lower() for t in topics}:
                    topics.append(topic.strip()[:80])
                    stored.topics = topics[-20:]
            stored.last_seen_at = now()
            stored.updated_at = now()
            note = session_note.strip()
            if note and session_id:
                thread = await session.get(CallSession, session_id)
                if thread is not None:
                    thread.summary = _append(thread.summary, f"- {_stamp()}: {note}")
                    thread.updated_at = now()
                    thread.last_activity_at = now()
            await session.commit()
            return stored

    async def note_call(self, number: str, *, transcript: str, session_id: str = "") -> None:
        """After a call: keep its transcript as "what we talked about last time"."""
        digest = (transcript or "").strip()[:1200]
        if not digest:
            return
        row = await self.ensure_profile(number)
        if row is None:
            return
        async with self.session_factory() as session:
            stored = await session.get(CallerProfile, row.id)
            if stored is None:
                return
            stored.summary = digest
            stored.call_count = (stored.call_count or 0) + 1
            stored.last_seen_at = now()
            stored.updated_at = now()
            if session_id:
                thread = await session.get(CallSession, session_id)
                if thread is not None:
                    thread.call_count = (thread.call_count or 0) + 1
                    thread.last_activity_at = now()
                    thread.updated_at = now()
            await session.commit()

    # -- sessions ---------------------------------------------------------

    async def ensure_session_for_intent(
        self, number: str, intent: str, *, context: str = ""
    ) -> CallSession | None:
        """The number's open thread, opened around this call's purpose if none.

        A call that never connects must still leave its reason behind: the
        next call (inbound or outbound) attaches the thread and picks the
        topic up instead of starting cold.
        """
        cleaned = _clean_number(number)
        if not cleaned:
            return None
        thread = await self.session_for_number(cleaned)
        if thread is not None:
            return thread
        intent = (intent or "").strip()
        if not intent:
            return None
        return await self.open_session(
            intent[:200], intent=intent, numbers=[cleaned], summary=context.strip() or None
        )

    async def open_session(
        self,
        subject: str,
        *,
        intent: str = "",
        numbers: list[str] | tuple[str, ...] = (),
        ttl_hours: float | None = None,
        summary: str | None = None,
    ) -> CallSession:
        hours = self.settings.session_ttl_hours if ttl_hours is None else ttl_hours
        created = now()
        thread = CallSession(
            id=new_id("sess"),
            subject=subject.strip()[:200] or "Call thread",
            intent=(intent or "").strip() or None,
            status="open",
            summary=summary,
            numbers=[_clean_number(n) for n in numbers if _clean_number(n)],
            call_count=0,
            created_at=created,
            updated_at=created,
            last_activity_at=created,
            expires_at=created + timedelta(hours=hours),
        )
        async with self.session_factory() as session:
            session.add(thread)
            await session.commit()
        return thread

    async def get_session(self, session_id: str) -> CallSession | None:
        if not session_id:
            return None
        async with self.session_factory() as session:
            return await session.get(CallSession, session_id)

    async def session_for_number(self, number: str) -> CallSession | None:
        """The number's newest open thread, expiring stale ones as it looks."""
        cleaned = _clean_number(number)
        if not cleaned:
            return None
        async with self.session_factory() as session:
            rows = (
                (
                    await session.execute(
                        select(CallSession)
                        .where(CallSession.status == "open")
                        .order_by(CallSession.last_activity_at.desc())
                    )
                )
                .scalars()
                .all()
            )
            found: CallSession | None = None
            expired = False
            for row in rows:
                expires = ensure_utc(row.expires_at)
                if expires is not None and expires <= now():
                    row.status = "closed"
                    row.updated_at = now()
                    expired = True
                    continue
                if found is None and cleaned in list(row.numbers or []):
                    found = row
            if expired:
                await session.commit()
            return found

    async def touch_session(self, session_id: str) -> None:
        if not session_id:
            return
        async with self.session_factory() as session:
            thread = await session.get(CallSession, session_id)
            if thread is not None:
                thread.last_activity_at = now()
                thread.updated_at = now()
                await session.commit()

    async def close_session(self, session_id: str, status: str = "closed") -> CallSession | None:
        async with self.session_factory() as session:
            thread = await session.get(CallSession, session_id)
            if thread is None:
                return None
            thread.status = "open" if status == "open" else "closed"
            thread.updated_at = now()
            await session.commit()
            return thread

    async def update_session(
        self,
        session_id: str,
        *,
        summary: str | None = None,
        status: str | None = None,
        ttl_hours: float | None = None,
    ) -> CallSession | None:
        async with self.session_factory() as session:
            thread = await session.get(CallSession, session_id)
            if thread is None:
                return None
            if summary and summary.strip():
                thread.summary = _append(thread.summary, f"- {_stamp()}: {summary.strip()}")
            if status:
                thread.status = "open" if status == "open" else "closed"
            if ttl_hours is not None:
                thread.expires_at = now() + timedelta(hours=ttl_hours)
            thread.updated_at = now()
            thread.last_activity_at = now()
            await session.commit()
            return thread

    async def brief_for_call(self, call_id: str) -> dict[str, str]:
        """Rebuild a call's prompt facts from the database.

        The media channel carries the call id: a profile and a thread are too
        long for a WebSocket query string, and a truncated one used to mean the
        model silently got no context at all. The media process reads the same
        row the gateway wrote before dialing.
        """
        if not call_id:
            return {}
        async with self.session_factory() as session:
            call = await session.get(Call, call_id)
            if call is None:
                return {}
            meta = dict(call.metadata_json or {})
            direction = call.direction or "outbound"
            number = (call.from_number if direction == "inbound" else call.to_number) or ""
            profile = None
            if meta.get("profile_id"):
                profile = await session.get(CallerProfile, str(meta["profile_id"]))
            if profile is None and number:
                profile = await self._select_profile(session, _clean_number(number))
            thread = None
            if meta.get("session_id"):
                thread = await session.get(CallSession, str(meta["session_id"]))
        intent = str(meta.get("intent") or "")
        if not intent and direction == "inbound":
            intent = self.settings.inbound_intent or ""
        info = {
            "direction": direction,
            "number": _clean_number(number),
            "intent": intent,
            "context": str(meta.get("context") or ""),
            "name": (profile.name if profile else "") or "",
            "relationship": (profile.relationship if profile else "") or "",
            "language": (profile.language if profile else "") or "",
            "profile": profile_background(profile) if profile else "",
            "session": session_background(thread) if thread else "",
            "session_id": thread.id if thread else "",
        }
        return {key: value for key, value in info.items() if value}

    # -- call linkage -----------------------------------------------------

    async def link_call(
        self, call_id: str, *, profile_id: str = "", session_id: str = ""
    ) -> None:
        """Record which profile/thread a call belongs to (in call metadata).

        The calls table is not altered: this rides in ``metadata_json`` so an
        existing database keeps working without a migration.
        """
        if not profile_id and not session_id:
            return
        async with self.session_factory() as session:
            row = await session.get(Call, call_id)
            if row is None:
                return
            meta = dict(row.metadata_json or {})
            if profile_id:
                meta["profile_id"] = profile_id
            if session_id:
                meta["session_id"] = session_id
            row.metadata_json = meta
            await session.commit()


async def build_call_info(
    store: ProfileStore | None,
    number: str,
    *,
    direction: str,
    intent: str = "",
    context: str = "",
    session_id: str = "",
    attach_session: bool = True,
) -> CallBrief:
    """Compose one call's information: who, which thread, and -- outbound only
    -- what it is for.

    Inbound passes no intent: the person calling is the one who knows why.
    """
    cleaned = _clean_number(number)
    if store is None or not cleaned:
        info = {"direction": direction, "number": cleaned}
        if direction == "outbound":
            info["intent"] = intent
            info["context"] = context
        return CallBrief(info={k: v for k, v in info.items() if v})

    profile = await store.ensure_profile(cleaned)
    thread = None
    if session_id:
        thread = await store.get_session(session_id)
    elif attach_session:
        thread = await store.session_for_number(cleaned)
    if thread is not None:
        await store.touch_session(thread.id)

    info: dict[str, str] = {
        "direction": direction,
        "number": cleaned,
        "intent": intent or "",
        "context": context or "",
        "name": (profile.name if profile else "") or "",
        "relationship": (profile.relationship if profile else "") or "",
        "language": (profile.language if profile else "") or "",
        "profile": profile_background(profile) if profile else "",
        "session": session_background(thread) if thread else "",
        "session_id": thread.id if thread else "",
    }
    return CallBrief(
        info={k: v for k, v in info.items() if v},
        profile_id=profile.id if profile else "",
        session_id=thread.id if thread else "",
    )
