#!/usr/bin/env python3
import argparse
import asyncio
import base64
import hashlib
import json
import os
import secrets
import sys
import time
import socket
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

from itunes_preview import TrackQuery, find_and_download_preview


SPOTIFY_AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_CURRENTLY_PLAYING_URL = "https://api.spotify.com/v1/me/player/currently-playing"
SPOTIFY_SCOPE = "user-read-currently-playing"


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


def resolve_env(value: str | None, env_name: str, required: bool = True) -> str | None:
    resolved = value or os.getenv(env_name)
    if required and not resolved:
        raise SystemExit(f"Missing --{env_name.lower().replace('_', '-')} or {env_name}")
    return resolved


def pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


class CallbackHandler(BaseHTTPRequestHandler):
    server: Any

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)
        self.server.auth_code = params.get("code", [None])[0]
        self.server.auth_state = params.get("state", [None])[0]
        self.server.auth_error = params.get("error", [None])[0]
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        if self.server.auth_error:
            self.wfile.write(f"Spotify login failed: {self.server.auth_error}\n".encode("utf-8"))
        else:
            self.wfile.write(b"Spotify login complete. You can close this tab.\n")

    def log_message(self, format: str, *args: Any) -> None:
        return


def http_post_form(url: str, data: dict[str, str]) -> dict[str, Any]:
    body = urlencode(data).encode("utf-8")
    request = Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "spotify-telegram-preview-mvp/0.1",
        },
        method="POST",
    )
    with urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def spotify_login(args: argparse.Namespace) -> int:
    print("Starting Spotify login...", flush=True)
    client_id = resolve_env(args.client_id, "SPOTIFY_CLIENT_ID")
    token_path = Path(args.token_file).expanduser().resolve()
    redirect_uri = args.redirect_uri
    verifier = secrets.token_urlsafe(64)[:96]
    state = secrets.token_urlsafe(24)

    auth_params = {
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "scope": SPOTIFY_SCOPE,
        "code_challenge_method": "S256",
        "code_challenge": pkce_challenge(verifier),
        "state": state,
    }
    auth_url = f"{SPOTIFY_AUTHORIZE_URL}?{urlencode(auth_params)}"

    parsed_redirect = urlparse(redirect_uri)
    if parsed_redirect.hostname not in {"127.0.0.1", "localhost"}:
        raise SystemExit("Use a localhost redirect URI, for example http://127.0.0.1:8888/callback")

    print("Open this Spotify authorization URL:", flush=True)
    print(auth_url, flush=True)
    print("", flush=True)
    if args.manual:
        redirected_url = input("Paste the full redirected URL here: ").strip()
        redirected = urlparse(redirected_url)
        redirected_params = parse_qs(redirected.query)
        auth_error = redirected_params.get("error", [None])[0]
        auth_code = redirected_params.get("code", [None])[0]
        auth_state = redirected_params.get("state", [None])[0]
    else:
        server = HTTPServer((parsed_redirect.hostname or "127.0.0.1", parsed_redirect.port or 8888), CallbackHandler)
        server.timeout = args.timeout
        server.auth_code = None
        server.auth_state = None
        server.auth_error = None

        print(f"Waiting for Spotify redirect on {redirect_uri}...", flush=True)
        server.handle_request()
        auth_error = server.auth_error
        auth_code = server.auth_code
        auth_state = server.auth_state

    if auth_error:
        raise SystemExit(f"Spotify authorization failed: {auth_error}")
    if not auth_code:
        raise SystemExit("Spotify did not return an authorization code.")
    if auth_state != state:
        raise SystemExit("Spotify state mismatch; aborting login.")

    token = http_post_form(
        SPOTIFY_TOKEN_URL,
        {
            "client_id": client_id,
            "grant_type": "authorization_code",
            "code": auth_code,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        },
    )
    token["expires_at"] = int(time.time()) + int(token.get("expires_in", 3600)) - 60
    token["client_id"] = client_id
    write_json(token_path, token)
    print(json.dumps({"ok": True, "token_file": str(token_path), "scope": token.get("scope")}, indent=2))
    return 0


def doctor(args: argparse.Namespace) -> int:
    redirect_uri = args.redirect_uri
    parsed_redirect = urlparse(redirect_uri)
    host = parsed_redirect.hostname or "127.0.0.1"
    port = parsed_redirect.port or 8888
    port_free = False
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, port))
            port_free = True
    except OSError:
        port_free = False

    report = {
        "spotify_client_id_present": bool(os.getenv("SPOTIFY_CLIENT_ID") or args.client_id),
        "token_file_exists": Path(args.token_file).expanduser().exists(),
        "redirect_uri": redirect_uri,
        "callback_host": host,
        "callback_port": port,
        "callback_port_free": port_free,
        "telegram_env": {
            "TELEGRAM_API_ID": bool(os.getenv("TELEGRAM_API_ID")),
            "TELEGRAM_API_HASH": bool(os.getenv("TELEGRAM_API_HASH")),
            "TELEGRAM_PHONE": bool(os.getenv("TELEGRAM_PHONE")),
            "TELEGRAM_CACHE_CHANNEL": bool(os.getenv("TELEGRAM_CACHE_CHANNEL")),
        },
    }
    print(json.dumps(report, indent=2, ensure_ascii=False), flush=True)
    return 0


def load_spotify_token(path: Path, client_id: str | None) -> dict[str, Any]:
    token = read_json(path)
    resolved_client_id = client_id or token.get("client_id") or os.getenv("SPOTIFY_CLIENT_ID")
    if not resolved_client_id:
        raise SystemExit("Missing SPOTIFY_CLIENT_ID and token file has no client_id.")

    if int(token.get("expires_at", 0)) > int(time.time()):
        return token

    refresh_token = token.get("refresh_token")
    if not refresh_token:
        raise SystemExit("Spotify token expired and no refresh_token is available. Run spotify-login again.")

    refreshed = http_post_form(
        SPOTIFY_TOKEN_URL,
        {
            "client_id": resolved_client_id,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        },
    )
    token.update(refreshed)
    token["refresh_token"] = refreshed.get("refresh_token") or refresh_token
    token["expires_at"] = int(time.time()) + int(token.get("expires_in", 3600)) - 60
    token["client_id"] = resolved_client_id
    write_json(path, token)
    return token


def spotify_get_current(token: dict[str, Any], market: str | None) -> dict[str, Any] | None:
    url = SPOTIFY_CURRENTLY_PLAYING_URL
    if market:
        url = f"{url}?{urlencode({'market': market})}"
    request = Request(
        url,
        headers={
            "Authorization": f"Bearer {token['access_token']}",
            "User-Agent": "spotify-telegram-preview-mvp/0.1",
        },
    )
    try:
        with urlopen(request, timeout=20) as response:
            if response.status == 204:
                return None
            body = response.read()
            if not body:
                return None
            return json.loads(body.decode("utf-8"))
    except HTTPError as error:
        details = error.read().decode("utf-8", errors="replace")
        raise SystemExit(f"Spotify API error {error.code}: {details}") from error


def extract_track(playback: dict[str, Any]) -> dict[str, Any] | None:
    item = playback.get("item")
    if not item or item.get("type") != "track":
        return None
    artists = [artist.get("name") for artist in item.get("artists", []) if artist.get("name")]
    album = item.get("album") or {}
    return {
        "spotify_track_id": item.get("uri") or f"spotify:track:{item.get('id')}",
        "spotify_id": item.get("id"),
        "is_playing": bool(playback.get("is_playing")),
        "progress_ms": playback.get("progress_ms"),
        "title": item.get("name"),
        "artist": ", ".join(artists),
        "album": album.get("name"),
        "duration_ms": item.get("duration_ms"),
        "external_url": (item.get("external_urls") or {}).get("spotify"),
    }


def current_track(args: argparse.Namespace) -> int:
    token = load_spotify_token(Path(args.token_file).expanduser().resolve(), args.client_id)
    playback = spotify_get_current(token, args.market)
    if not playback:
        print(json.dumps({"is_playing": False, "track": None}, indent=2, ensure_ascii=False))
        return 0
    track = extract_track(playback)
    print(json.dumps({"is_playing": bool(playback.get("is_playing")), "track": track}, indent=2, ensure_ascii=False))
    return 0


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return read_json(path)


async def sync_once(args: argparse.Namespace) -> int:
    print("Sync: loading Telegram client module...", flush=True)
    import telegram_cache

    print("Sync: loading Spotify token...", flush=True)
    token = load_spotify_token(Path(args.token_file).expanduser().resolve(), args.client_id)
    print("Sync: reading Spotify currently playing...", flush=True)
    playback = spotify_get_current(token, args.market)
    if not playback:
        print(json.dumps({"status": "nothing_playing"}, indent=2))
        return 0

    track = extract_track(playback)
    if not track:
        print(json.dumps({"status": "unsupported_item", "item_type": (playback.get("item") or {}).get("type")}, indent=2))
        return 0
    if not track["is_playing"] and not args.include_paused:
        print(json.dumps({"status": "paused", "track": track}, indent=2, ensure_ascii=False))
        return 0

    state_path = Path(args.state_file).expanduser().resolve()
    state = load_state(state_path)
    if not args.force and state.get("last_saved_spotify_track_id") == track["spotify_track_id"]:
        print(json.dumps({"status": "already_current", "track": track}, indent=2, ensure_ascii=False))
        return 0

    print(
        f"Sync: current track is {track['artist']} - {track['title']} "
        f"({track['spotify_track_id']})",
        flush=True,
    )
    db_path = Path(args.db).expanduser().resolve()
    db = telegram_cache.load_db(db_path)
    entry = db["tracks"].get(track["spotify_track_id"])

    if not entry:
        print("Sync: track is missing in Telegram cache; searching iTunes preview...", flush=True)
        try:
            metadata = find_and_download_preview(
                query=TrackQuery(
                    artist=track["artist"],
                    title=track["title"],
                    album=track["album"],
                    duration_ms=track["duration_ms"],
                    country=args.itunes_country,
                ),
                output_dir=Path(args.preview_dir),
                limit=args.itunes_limit,
                min_score=args.min_score,
            )
        except RuntimeError as error:
            print(json.dumps(
                {
                    "status": "itunes_preview_failed",
                    "error": str(error),
                    "track": track,
                },
                indent=2,
                ensure_ascii=False,
            ))
            return 2
        metadata["spotify_track_id"] = track["spotify_track_id"]
        metadata["spotify"] = track
        metadata_path = Path(metadata["local_preview"]).with_suffix(".json")
        write_json(metadata_path, metadata)

        print("Sync: uploading preview to Telegram cache channel...", flush=True)
        upload_args = argparse.Namespace(
            api_id=args.api_id,
            api_hash=args.api_hash,
            phone=args.phone,
            session=args.session,
            db=args.db,
            channel=args.channel,
            preview=metadata["local_preview"],
            metadata=str(metadata_path),
            spotify_track_id=track["spotify_track_id"],
        )
        await telegram_cache.upload(upload_args)
    else:
        print("Sync: found existing Telegram cache entry.", flush=True)

    print("Sync: saving Telegram profile music...", flush=True)
    save_args = argparse.Namespace(
        api_id=args.api_id,
        api_hash=args.api_hash,
        phone=args.phone,
        session=args.session,
        db=args.db,
        spotify_track_id=track["spotify_track_id"],
    )
    await telegram_cache.save_music(save_args)

    state["last_saved_spotify_track_id"] = track["spotify_track_id"]
    state["last_saved_at"] = int(time.time())
    state["last_track"] = track
    write_json(state_path, state)
    print(json.dumps({"status": "synced", "track": track}, indent=2, ensure_ascii=False))
    return 0


async def watch(args: argparse.Namespace) -> int:
    while True:
        try:
            await sync_once(args)
        except Exception as error:
            print(f"sync error: {error}", file=sys.stderr)
        await asyncio.sleep(args.interval)


def add_spotify_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--client-id")
    parser.add_argument("--token-file", default=".spotify_token.json")
    parser.add_argument("--market")


def add_telegram_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--api-id")
    parser.add_argument("--api-hash")
    parser.add_argument("--phone")
    parser.add_argument("--session", default=".telegram_preview_cache")
    parser.add_argument("--db", default="cache_db.json")
    parser.add_argument("--channel")


def add_sync_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--preview-dir", default="previews")
    parser.add_argument("--state-file", default=".bridge_state.json")
    parser.add_argument("--itunes-country", default="us")
    parser.add_argument("--itunes-limit", type=int, default=10)
    parser.add_argument("--min-score", type=float, default=65)
    parser.add_argument("--include-paused", action="store_true")
    parser.add_argument("--force", action="store_true")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Sync Spotify currently playing track into Telegram profile music.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    login_parser = subparsers.add_parser("spotify-login")
    login_parser.add_argument("--client-id")
    login_parser.add_argument("--token-file", default=".spotify_token.json")
    login_parser.add_argument("--redirect-uri", default="http://127.0.0.1:8888/callback")
    login_parser.add_argument("--manual", action="store_true")
    login_parser.add_argument("--timeout", type=int, default=180)

    current_parser = subparsers.add_parser("current")
    add_spotify_args(current_parser)

    doctor_parser = subparsers.add_parser("doctor")
    doctor_parser.add_argument("--client-id")
    doctor_parser.add_argument("--token-file", default=".spotify_token.json")
    doctor_parser.add_argument("--redirect-uri", default="http://127.0.0.1:8888/callback")

    sync_parser = subparsers.add_parser("sync-once")
    add_spotify_args(sync_parser)
    add_telegram_args(sync_parser)
    add_sync_args(sync_parser)

    watch_parser = subparsers.add_parser("watch")
    add_spotify_args(watch_parser)
    add_telegram_args(watch_parser)
    add_sync_args(watch_parser)
    watch_parser.add_argument("--interval", type=int, default=30)

    return parser


async def main() -> int:
    load_env_file()
    args = build_parser().parse_args()
    if args.command == "spotify-login":
        return spotify_login(args)
    if args.command == "current":
        return current_track(args)
    if args.command == "doctor":
        return doctor(args)
    if args.command == "sync-once":
        return await sync_once(args)
    if args.command == "watch":
        return await watch(args)
    raise SystemExit(f"Unknown command: {args.command}")


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
