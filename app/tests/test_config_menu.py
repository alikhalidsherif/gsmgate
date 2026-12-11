"""Config menu: validation and a lossless .env round-trip."""

from __future__ import annotations

from app import config_menu


def test_validate_known_shapes():
    assert config_menu.validate("GSMGATE_BACKEND", "asterisk") is None
    assert config_menu.validate("GSMGATE_BACKEND", "modem") is not None
    assert config_menu.validate("GSMGATE_ARMED", "true") is None
    assert config_menu.validate("GSMGATE_ARMED", "yes please") is not None
    assert config_menu.validate("GSMGATE_CONVERSATION_BRAIN", "gemini_live") is None
    assert config_menu.validate("GSMGATE_PORT", "96x0") is not None
    # Unknown keys are not constrained (they belong to another tool).
    assert config_menu.validate("SOME_OTHER_TOOL", "whatever") is None


def test_secrets_are_masked():
    assert config_menu.masked("GSMGATE_API_TOKENS", "abcdefgh12345678") == "abcd…5678"
    assert config_menu.masked("GSMGATE_API_TOKENS", "short") == "••••"
    assert config_menu.masked("GSMGATE_PORT", "9600") == "9600"


def test_env_round_trip_keeps_comments_and_unknown_keys(tmp_path):
    env = tmp_path / ".env"
    env.write_text(
        "# gateway settings\n"
        "GSMGATE_PORT=9600\n"
        "SOME_OTHER_TOOL=keep me\n"
        "\n"
        "# trailing comment\n"
        "GSMGATE_ARMED=true\n"
    )
    lines, values = config_menu.read_env(env)
    assert values == {"GSMGATE_PORT": "9600", "SOME_OTHER_TOOL": "keep me", "GSMGATE_ARMED": "true"}
    config_menu.write_env({"GSMGATE_ARMED": "false", "GSMGATE_NEW_KEY": "added"}, env)
    text = env.read_text()
    assert "# gateway settings" in text
    assert "SOME_OTHER_TOOL=keep me" in text
    assert "GSMGATE_ARMED=false" in text
    assert "GSMGATE_NEW_KEY=added" in text
    # Position of existing keys is preserved; the new key was appended.
    assert text.index("GSMGATE_PORT") < text.index("GSMGATE_ARMED") < text.index("GSMGATE_NEW_KEY")
    # The old file is backed up next to the new one.
    assert (tmp_path / ".env.bak").exists()
