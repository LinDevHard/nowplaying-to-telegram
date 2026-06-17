#!/usr/bin/env python3
import argparse
import asyncio
import json
import os
import re
from pathlib import Path
from typing import Any

from telethon import TelegramClient, functions, utils
from telethon.errors import RPCError, UserAlreadyParticipantError
from telethon.tl.types import DocumentAttributeAudio, InputDocument


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def load_env_file(path: Path = Path(".env")) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("\"'")
        if key and key not in os.environ:
            os.environ[key] = value


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def load_db(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"tracks": {}, "messages": []}
    data = read_json(path)
    data.setdefault("tracks", {})
    data.setdefault("messages", [])
    return data


def get_audio_attribute(document: Any) -> DocumentAttributeAudio | None:
    for attribute in getattr(document, "attributes", []) or []:
        if isinstance(attribute, DocumentAttributeAudio):
            return attribute
    return None


def serialize_document(document: Any) -> dict[str, Any]:
    audio = get_audio_attribute(document)
    return {
        "id": document.id,
        "access_hash": document.access_hash,
        "file_reference_hex": bytes(document.file_reference or b"").hex(),
        "mime_type": document.mime_type,
        "size": document.size,
        "audio": {
            "duration": getattr(audio, "duration", None),
            "title": getattr(audio, "title", None),
            "performer": getattr(audio, "performer", None),
        }
        if audio
        else None,
    }


def input_document_from_serialized(data: dict[str, Any]) -> InputDocument:
    return InputDocument(
        id=int(data["id"]),
        access_hash=int(data["access_hash"]),
        file_reference=bytes.fromhex(data.get("file_reference_hex") or ""),
    )


def resolve_arg(value: str | None, env_name: str, required: bool = True) -> str | None:
    resolved = value or os.getenv(env_name)
    if required and not resolved:
        raise SystemExit(f"Missing --{env_name.lower().replace('_', '-')} or {env_name}")
    return resolved


def extract_invite_hash(value: str) -> str | None:
    value = value.strip()
    patterns = [
        r"^(?:https?://)?t\.me/\+([A-Za-z0-9_-]+)$",
        r"^(?:https?://)?telegram\.me/\+([A-Za-z0-9_-]+)$",
        r"^(?:https?://)?t\.me/joinchat/([A-Za-z0-9_-]+)$",
        r"^(?:https?://)?telegram\.me/joinchat/([A-Za-z0-9_-]+)$",
    ]
    for pattern in patterns:
        match = re.match(pattern, value)
        if match:
            return match.group(1)
    if re.match(r"^[A-Za-z0-9_-]{12,}$", value) and not value.startswith("@"):
        return value
    return None


async def resolve_cache_entity(client: TelegramClient, channel: str) -> Any:
    invite_hash = extract_invite_hash(channel)
    if not invite_hash:
        return await client.get_entity(channel)

    try:
        updates = await client(functions.messages.ImportChatInviteRequest(invite_hash))
    except UserAlreadyParticipantError:
        invite = await client(functions.messages.CheckChatInviteRequest(invite_hash))
        chat = getattr(invite, "chat", None)
        if chat is not None:
            return chat
        title = getattr(invite, "title", None)
        if title:
            async for dialog in client.iter_dialogs():
                if dialog.name == title:
                    return dialog.entity
        raise SystemExit(
            "This account is already in the private channel, but Telegram did not return "
            "the channel entity from the invite link. Pass a numeric channel id or assign "
            "a temporary @username to the channel."
        )

    chats = getattr(updates, "chats", None) or []
    if chats:
        return chats[0]
    raise SystemExit("Imported invite link, but Telegram did not return a channel/chat entity.")


def derive_caption(metadata: dict[str, Any], spotify_track_id: str | None) -> str:
    match = metadata.get("match", {})
    artist = match.get("artist") or metadata.get("query", {}).get("artist") or "Unknown artist"
    title = match.get("title") or metadata.get("query", {}).get("title") or "Unknown title"
    lines = [f"{artist} - {title}", "source: itunes-preview"]
    if spotify_track_id:
        lines.append(f"spotify: {spotify_track_id}")
    if match.get("itunes_track_url"):
        lines.append(f"itunes: {match['itunes_track_url']}")
    return "\n".join(lines)


def audio_attributes(metadata: dict[str, Any]) -> list[DocumentAttributeAudio]:
    match = metadata.get("match", {})
    duration = int((match.get("duration_ms") or 0) / 1000)
    if duration <= 0:
        duration = 30
    return [
        DocumentAttributeAudio(
            duration=duration,
            title=match.get("title"),
            performer=match.get("artist"),
        )
    ]


async def upload(args: argparse.Namespace) -> int:
    api_id = int(resolve_arg(args.api_id, "TELEGRAM_API_ID"))
    api_hash = resolve_arg(args.api_hash, "TELEGRAM_API_HASH")
    phone = resolve_arg(args.phone, "TELEGRAM_PHONE")
    cache_channel = resolve_arg(args.channel, "TELEGRAM_CACHE_CHANNEL")

    preview_path = Path(args.preview).expanduser().resolve()
    metadata_path = Path(args.metadata).expanduser().resolve() if args.metadata else preview_path.with_suffix(".json")
    db_path = Path(args.db).expanduser().resolve()
    session_path = Path(args.session).expanduser().resolve()

    metadata = read_json(metadata_path)
    spotify_track_id = args.spotify_track_id or metadata.get("spotify_track_id")

    client = TelegramClient(str(session_path), api_id, api_hash)
    try:
        await client.start(phone=phone)

        entity = await resolve_cache_entity(client, cache_channel)
        caption = derive_caption(metadata, spotify_track_id)

        message = await client.send_file(
            entity,
            file=str(preview_path),
            caption=caption,
            attributes=audio_attributes(metadata),
            supports_streaming=True,
        )

        if not message.document:
            raise SystemExit("Telegram upload succeeded, but the resulting message has no document.")

        db = load_db(db_path)
        entry = {
            "spotify_track_id": spotify_track_id,
            "chat_id": utils.get_peer_id(entity),
            "raw_entity_id": getattr(entity, "id", None),
            "message_id": message.id,
            "document": serialize_document(message.document),
            "itunes": metadata.get("match", {}),
            "local_preview": str(preview_path),
        }

        db["messages"].append(entry)
        if spotify_track_id:
            db["tracks"][spotify_track_id] = entry
        write_json(db_path, db)
    finally:
        await client.disconnect()

    print(json.dumps(entry, indent=2, ensure_ascii=False))
    return 0


async def save_music(args: argparse.Namespace) -> int:
    api_id = int(resolve_arg(args.api_id, "TELEGRAM_API_ID"))
    api_hash = resolve_arg(args.api_hash, "TELEGRAM_API_HASH")
    phone = resolve_arg(args.phone, "TELEGRAM_PHONE")

    db = load_db(Path(args.db).expanduser().resolve())
    entry = db["tracks"].get(args.spotify_track_id)
    if not entry:
        raise SystemExit(f"No DB entry for Spotify track ID: {args.spotify_track_id}")

    client = TelegramClient(str(Path(args.session).expanduser().resolve()), api_id, api_hash)
    try:
        await client.start(phone=phone)

        save_music_request = getattr(functions.account, "SaveMusicRequest", None)
        if not save_music_request:
            raise SystemExit(
                "Your installed Telethon build does not expose account.SaveMusicRequest yet. "
                "Upload/linking still works; profile save needs a newer Telethon layer or raw TL patch."
            )

        try:
            result = await client(save_music_request(
                id=input_document_from_serialized(entry["document"]),
                unsave=False,
            ))
        except RPCError as error:
            raise SystemExit(f"Telegram RPC error: {error}") from error
    finally:
        await client.disconnect()

    print(json.dumps({"ok": bool(result), "spotify_track_id": args.spotify_track_id}, indent=2))
    return 0


def unlink(args: argparse.Namespace) -> int:
    db_path = Path(args.db).expanduser().resolve()
    db = load_db(db_path)
    removed = db["tracks"].pop(args.spotify_track_id, None)
    if removed:
        for message in db["messages"]:
            if message.get("spotify_track_id") == args.spotify_track_id:
                message["unlinked"] = True
        write_json(db_path, db)
    print(json.dumps({"removed": bool(removed), "spotify_track_id": args.spotify_track_id}, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Upload iTunes previews to a private Telegram music cache.")
    parser.add_argument("--api-id")
    parser.add_argument("--api-hash")
    parser.add_argument("--phone")
    parser.add_argument("--session", default=".telegram_preview_cache")
    parser.add_argument("--db", default="cache_db.json")

    subparsers = parser.add_subparsers(dest="command", required=True)

    upload_parser = subparsers.add_parser("upload-preview")
    upload_parser.add_argument("--channel", help="Private channel username, invite-resolved name, or numeric id.")
    upload_parser.add_argument("--preview", required=True)
    upload_parser.add_argument("--metadata")
    upload_parser.add_argument("--spotify-track-id")

    save_parser = subparsers.add_parser("save-music")
    save_parser.add_argument("--spotify-track-id", required=True)

    unlink_parser = subparsers.add_parser("unlink")
    unlink_parser.add_argument("--spotify-track-id", required=True)

    return parser


async def main() -> int:
    load_env_file()
    args = build_parser().parse_args()
    if args.command == "upload-preview":
        return await upload(args)
    if args.command == "save-music":
        return await save_music(args)
    if args.command == "unlink":
        return unlink(args)
    raise SystemExit(f"Unknown command: {args.command}")


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
