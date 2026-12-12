from __future__ import annotations

from functools import cached_property

from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.time import DEFAULT_TIMEZONE

ENV_PREFIX = "GSMGATE_"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix=ENV_PREFIX, env_file=".env", extra="ignore")

    host: str = "127.0.0.1"
    port: int = 9600
    log_level: str = "INFO"
    # Human-facing times (CLI, notifications, prompt stamps) and the daily
    # cap boundary. Any IANA zone or fixed offset; storage/API stay UTC.
    timezone: str = DEFAULT_TIMEZONE

    database_url: str = "sqlite+aiosqlite:///./data/gsmgate.db"
    recordings_dir: str = "./data/recordings"
    messages_dir: str = "./data/messages"

    api_tokens: str = ""
    # Opt-in: when true, tokens may carry scopes as 'secret:scope1,scope2'
    # (see app/core/auth.py). Off by default: any valid token is admin.
    api_scopes: bool = False
    internal_token: str = ""

    backend: str = "fake"

    armed: bool = False
    # Persist the runtime arm/kill state in .env so a restart keeps it.
    persist_state: bool = True
    kill_switch: bool = False
    allow_dev_sim: bool = True

    outbound_allowlist: str = ""
    max_calls_per_hour: int = 5
    max_minutes_per_day: int = 15
    max_ring_seconds: int = 30
    max_call_seconds: int = 120
    max_message_seconds: int = 60
    default_answer_timeout_seconds: int = 25
    default_record_seconds: int = 20
    record_silence_seconds: int = 4
    conversation_opener: str = "Hey, it's Ax. What's up?"
    conversation_brain: str = "harness"  # "harness" (STT->LLM->TTS) or "gemini_live" (speech-to-speech)
    conversation_prompt: str = ""
    # Optional language preference for the call ("No preference. Follow their
    # lead." when unset): AX follows the speaker's language anyway.
    conversation_language: str = ""
    # MINIMAL = fast default; LOW/MEDIUM/HIGH = background reasoning (the
    # model talks while it plans). Tools must be NON_BLOCKING above MINIMAL.
    gemini_thinking_level: str = "MINIMAL"
    gemini_search: bool = False  # Google Search tool; needs paid grounding quota
    conversation_mode: str = "turn"  # "turn" (record-per-turn) or "realtime" (media server)
    media_connection_id: str = "gsmgate"
    ari_app: str = "personal_gateway"
    cooldown_seconds: int = 3

    phone_device: str = "zte_a31"

    ami_host: str = "127.0.0.1"
    ami_port: int = 5038
    ami_username: str = "gsmgate"
    ami_password: str = ""

    ari_base_url: str = "http://127.0.0.1:8088"
    ari_username: str = "gsmgate"
    ari_password: str = ""
    ari_app: str = "personal_gateway"

    asterisk_sounds_dir: str = "/var/lib/asterisk/sounds/en"
    asterisk_spool_dir: str = "/var/spool/asterisk/recording"

    asterisk_cli_probe: bool = False
    asterisk_bin: str = "/usr/sbin/asterisk"

    tts_provider: str = "disabled"
    tts_voice: str = ""
    # Gemini Live voice (prebuilt names: Puck, Charon, Kore, Fenrir, Aoede,
    # Cleo, ...). The API accepts unknown names silently, so verify by ear.
    gemini_voice: str = "Cleo"
    stt_provider: str = "disabled"
    stt_model: str = "base"
    notify_url: str = ""
    notify_secret: str = ""
    brain_provider: str = "canned"
    brain_url: str = ""
    brain_secret: str = ""
    brain_timeout_seconds: float = 30.0
    conversation_max_turns: int = 4
    # Realtime call: end it when nobody has spoken for this long.
    conversation_idle_timeout_seconds: float = 30.0
    # Cross-call memory: caller profiles and multi-call sessions. Off = no
    # profiles, no memory tool, no session carry-over (nothing is written).
    memory_enabled: bool = True
    # How long a call thread stays resumable (order food today, ask about
    # delivery tonight). After this, a new call starts a fresh thread.
    session_ttl_hours: float = 12.0

    # Inbound recipe: voicemail by default; a stock sound greets callers.
    inbound_greeting_sound: str = "vm-intro"
    inbound_greeting_message_id: str = ""
    inbound_converse: bool = False
    inbound_intent: str = ""
    # Who gets the conversation instead of voicemail: comma-separated E.164
    # numbers or prefixes ending in '*' (same syntax as the outbound
    # allowlist). Empty = every caller gets voicemail.
    inbound_converse_allowlist: str = ""
    # Hard cap on a voicemail message, whatever the caller does.
    inbound_max_record_seconds: int = 120
    # A caller who says nothing for this long after the greeting gets hung up
    # on instead of recording a minute of silence.
    inbound_silence_seconds: int = 10
    # Optional DTMF menu played on an answered inbound call. The name is
    # looked up in the menu registry ("main" is built in); empty keeps the
    # old behaviour (voicemail or allowlisted conversation directly).
    inbound_menu: str = ""
    # Sound played by the built-in main menu (a name in the Asterisk sounds
    # dir, e.g. menu-main). Synthesize one as a message and set the message's
    # sound name here.
    inbound_menu_prompt: str = "menu-main"
    inbound_menu_help_prompt: str = "menu-help"
    # Sounds used by the built-in outbound ``outreach`` menu. The per-call
    # menu itself is chosen on the outbound request ("menu": "outreach").
    outbound_menu_prompt: str = "menu-outreach"
    outbound_menu_detail_prompt: str = "menu-outreach-more"
    # Built-in ``demo`` menu (actions/secret code). Prompts are Asterisk
    # sound names; demo_menu_code is the code that unlocks the action.
    demo_menu_prompt: str = "menu-demo"
    demo_menu_code_prompt: str = "menu-code"
    demo_menu_granted_prompt: str = "menu-granted"
    demo_menu_denied_prompt: str = "menu-denied"
    demo_menu_code: str = "4242"

    @property
    def api_token_set(self) -> frozenset[str]:
        return frozenset(t.strip() for t in self.api_tokens.split(",") if t.strip())

    @cached_property
    def allowlist(self) -> tuple[str, ...]:
        return tuple(n.strip() for n in self.outbound_allowlist.split(",") if n.strip())

    @cached_property
    def inbound_converse_numbers(self) -> tuple[str, ...]:
        return tuple(n.strip() for n in self.inbound_converse_allowlist.split(",") if n.strip())
