"""Caller profiles and multi-call sessions: memory that outlives one call."""

from __future__ import annotations

from app.adapters.storage.database import build_engine, init_schema, make_session_factory
from app.core.config import Settings
from app.services.profiles import ProfileStore, build_call_info

NUMBER = "+251911000111"


async def _store(tmp_path) -> ProfileStore:
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path}/profiles.db",
        api_tokens="t",
        outbound_allowlist="",
    )
    engine = build_engine(settings)
    await init_schema(engine)
    return ProfileStore(settings, make_session_factory(engine))


async def test_first_contact_creates_a_profile_with_nothing_invented(tmp_path):
    store = await _store(tmp_path)
    brief = await build_call_info(store, NUMBER, direction="inbound")
    assert brief.profile_id.startswith("prof_")
    assert brief.info["direction"] == "inbound"
    assert brief.info["number"] == NUMBER
    # An inbound call has no declared purpose: the caller knows why they rang.
    assert "intent" not in brief.info
    # And nothing about the person is invented to fill the template.
    assert "name" not in brief.info
    assert "profile" not in brief.info


async def test_outbound_carries_who_and_why(tmp_path):
    store = await _store(tmp_path)
    await store.remember(
        NUMBER, name="Daniel", relationship="Ash's friend", language="Amharic"
    )
    brief = await build_call_info(
        store, NUMBER, direction="outbound", intent="Confirm tomorrow's delivery"
    )
    assert brief.info["direction"] == "outbound"
    assert brief.info["intent"] == "Confirm tomorrow's delivery"
    assert brief.info["name"] == "Daniel"
    assert brief.info["relationship"] == "Ash's friend"
    assert brief.info["language"] == "Amharic"


async def test_remember_keeps_facts_topics_and_thread_progress(tmp_path):
    store = await _store(tmp_path)
    thread = await store.open_session("Order food", intent="Order dinner", numbers=[NUMBER])
    await store.remember(
        NUMBER,
        fact="Works in Dubai",
        topic="football",
        session_note="Ordered two doro wat to Bole",
        session_id=thread.id,
    )
    brief = await build_call_info(store, NUMBER, direction="outbound")
    assert "Works in Dubai" in brief.info["profile"]
    assert "football" in brief.info["profile"]
    assert brief.session_id == thread.id
    # The thread's own purpose is memory, not a purpose assigned to this call.
    assert "Order dinner" in brief.info["session"]
    assert "Ordered two doro wat" in brief.info["session"]


async def test_expired_sessions_are_not_resumed(tmp_path):
    store = await _store(tmp_path)
    await store.open_session("Old errand", numbers=[NUMBER], ttl_hours=-1)
    assert await store.session_for_number(NUMBER) is None
    fresh = await store.open_session("Today's errand", numbers=[NUMBER], ttl_hours=2)
    found = await store.session_for_number(NUMBER)
    assert found is not None
    assert found.id == fresh.id


async def test_a_thread_only_resumes_for_its_own_numbers(tmp_path):
    store = await _store(tmp_path)
    await store.open_session("Delivery", numbers=[NUMBER])
    other = await build_call_info(store, "+251911000999", direction="outbound")
    assert other.session_id == ""
    assert "session" not in other.info


async def test_a_call_brief_can_be_rebuilt_from_the_database(tmp_path):
    store = await _store(tmp_path)
    from app.core.ids import now
    from app.domain.models import Call

    async with store.session_factory() as session:
        session.add(
            Call(
                id="call_rebuild",
                direction="outbound",
                status="dialing",
                to_number=NUMBER,
                phone_device="test",
                created_at=now(),
                metadata_json={"intent": "Confirm the order", "context": "He is at home"},
            )
        )
        await session.commit()
    brief = await build_call_info(store, NUMBER, direction="outbound")
    thread = await store.open_session("Order food", numbers=[NUMBER])
    await store.link_call(
        "call_rebuild", profile_id=brief.profile_id, session_id=thread.id
    )
    await store.remember(NUMBER, name="Daniel", fact="Works in Dubai")

    rebuilt = await store.brief_for_call("call_rebuild")
    assert rebuilt["direction"] == "outbound"
    assert rebuilt["number"] == NUMBER
    assert rebuilt["intent"] == "Confirm the order"
    assert rebuilt["context"] == "He is at home"
    assert rebuilt["name"] == "Daniel"
    assert "Works in Dubai" in rebuilt["profile"]
    assert rebuilt["session_id"] == thread.id
    assert await store.brief_for_call("call_missing") == {}


async def test_the_transcript_becomes_what_we_talked_about_last_time(tmp_path):
    store = await _store(tmp_path)
    await store.note_call(NUMBER, transcript="AX: Hey\nCaller: I want pizza")
    profile = await store.ensure_profile(NUMBER)
    assert profile.call_count == 1
    assert "pizza" in (profile.summary or "")
    brief = await build_call_info(store, NUMBER, direction="inbound")
    assert "What you talked about last time" in brief.info["profile"]


def test_profiles_and_sessions_have_an_api(client):
    from .conftest import auth

    created = client.post(
        "/v1/sessions",
        headers=auth(),
        json={"subject": "Order food", "intent": "Order dinner", "numbers": [NUMBER]},
    )
    assert created.status_code == 200, created.text
    session_id = created.json()["session_id"]

    updated = client.patch(
        f"/v1/profiles/{NUMBER}", headers=auth(), json={"name": "Daniel", "topics": ["football"]}
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["name"] == "Daniel"

    profile = client.get(f"/v1/profiles/{NUMBER}", headers=auth())
    assert profile.json()["topics"] == ["football"]
    assert profile.json()["number"] == NUMBER

    listed = client.get("/v1/sessions?status=open", headers=auth()).json()["sessions"]
    assert [row["session_id"] for row in listed] == [session_id]

    closed = client.patch(f"/v1/sessions/{session_id}", headers=auth(), json={"status": "closed"})
    assert closed.json()["status"] == "closed"
    assert client.get(f"/v1/sessions/{session_id}", headers=auth()).json()["status"] == "closed"


def test_unknown_profile_is_404(client):
    from .conftest import auth

    response = client.get("/v1/profiles/+251911000777", headers=auth())
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "profile_not_found"


def test_an_outbound_call_resumes_the_open_thread_for_that_number(client):
    from .conftest import auth, wait_terminal

    client.app.state.settings.conversation_mode = "turn"
    session_id = client.post(
        "/v1/sessions",
        headers=auth(),
        json={"subject": "Delivery", "numbers": ["+251911000000"]},
    ).json()["session_id"]
    response = client.post(
        "/v1/calls/outbound",
        headers={**auth(), "Idempotency-Key": "thread-1"},
        json={"to": "+251911000000", "converse": True},
    )
    assert response.status_code == 202, response.text
    final = wait_terminal(client, response.json()["call_id"])
    assert final["metadata"]["session_id"] == session_id


async def test_a_missed_call_leaves_its_intent_on_a_thread(tmp_path):
    store = await _store(tmp_path)
    thread = await store.ensure_session_for_intent(NUMBER, "Ask about Obsidyun")
    assert thread is not None
    assert thread.intent == "Ask about Obsidyun"
    # The callback attaches that thread instead of starting cold.
    brief = await build_call_info(store, NUMBER, direction="inbound")
    assert brief.session_id == thread.id
    assert "Obsidyun" in brief.info["session"]
    # A second attempt reuses the thread instead of opening another.
    again = await store.ensure_session_for_intent(NUMBER, "Ask about Obsidyun")
    assert again is not None
    assert again.id == thread.id


async def test_ax_opens_a_thread_itself_through_the_remember_tool(tmp_path):
    store = await _store(tmp_path)
    from app.services.engines.duplex import DuplexEngine

    remember = DuplexEngine(store.settings, profiles=store)._remember_callback(
        {"number": NUMBER}
    )
    await remember(
        {
            "name": "Daniel",
            "session_subject": "Order food",
            "session_intent": "Order dinner",
            "session_note": "Ordered two doro wat to Bole",
        }
    )
    thread = await store.session_for_number(NUMBER)
    assert thread is not None
    assert thread.subject == "Order food"
    assert thread.intent == "Order dinner"
    assert "two doro wat" in (thread.summary or "")

    # A later note in the same call joins the thread it just opened.
    await remember({"session_note": "Driver will call when outside"})
    refreshed = await store.get_session(thread.id)
    assert refreshed is not None
    assert "Driver will call" in (refreshed.summary or "")
    assert await store.session_for_number(NUMBER) is not None
