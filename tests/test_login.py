import importlib.util
import stat
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("login", ROOT / "login.py")
login = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(login)


def test_upsert_env_replaces_existing_keys_and_appends_missing() -> None:
    # [GIVEN] .env with an empty TG_SESSION and unrelated settings
    text = "MCP_SECRET_PATH=abc\nTG_SESSION=\n# TG_API_ID=commented\nLOG_LEVEL=INFO\n"

    # [WHEN]
    result = login.upsert_env(text, {"TG_API_ID": "1", "TG_API_HASH": "h", "TG_SESSION": "s=="})

    # [THEN] existing key replaced in place, comments kept, missing keys appended once
    assert result == (
        "MCP_SECRET_PATH=abc\nTG_SESSION=s==\n# TG_API_ID=commented\nLOG_LEVEL=INFO\nTG_API_ID=1\nTG_API_HASH=h\n"
    )


def test_write_env_file_updates_in_place_with_private_mode(tmp_path: Path) -> None:
    # [GIVEN]
    env = tmp_path / ".env"
    env.write_text("MCP_SECRET_PATH=abc\n")
    env.chmod(0o644)
    inode = env.stat().st_ino

    # [WHEN]
    login.write_env_file(env, {"TG_SESSION": "s"})

    # [THEN] same inode (works for a single-file bind mount), mode 600
    assert env.read_text() == "MCP_SECRET_PATH=abc\nTG_SESSION=s\n"
    assert env.stat().st_ino == inode
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
