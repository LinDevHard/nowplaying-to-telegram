#!/usr/bin/env python3
import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote_plus
from urllib.request import Request, urlopen


ITUNES_SEARCH_URL = "https://itunes.apple.com/search"


@dataclass
class TrackQuery:
    artist: str
    title: str
    album: str | None = None
    duration_ms: int | None = None
    country: str = "us"


def normalize(value: str | None) -> str:
    if not value:
        return ""
    value = value.casefold()
    value = re.sub(r"\([^)]*\)|\[[^]]*]", " ", value)
    value = re.sub(r"feat\.?|ft\.?", " ", value)
    value = re.sub(r"[^a-z0-9а-яё]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def token_set(value: str) -> set[str]:
    return {part for part in value.split() if len(part) > 1}


def token_overlap(left: str, right: str) -> float:
    left_tokens = token_set(left)
    right_tokens = token_set(right)
    if not left_tokens or not right_tokens:
        return 0.0
    return len(left_tokens & right_tokens) / max(len(left_tokens), len(right_tokens))


def fetch_json(url: str) -> dict[str, Any]:
    request = Request(url, headers={"User-Agent": "spotify-telegram-preview-mvp/0.1"})
    try:
        with urlopen(request, timeout=20) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        raise RuntimeError(f"iTunes API error {error.code} for {url}") from error
    except URLError as error:
        raise RuntimeError(f"iTunes API network error for {url}: {error}") from error


def download(url: str, destination: Path) -> None:
    request = Request(url, headers={"User-Agent": "spotify-telegram-preview-mvp/0.1"})
    with urlopen(request, timeout=40) as response:
        destination.write_bytes(response.read())


def score_result(query: TrackQuery, item: dict[str, Any]) -> float:
    artist = normalize(item.get("artistName"))
    title = normalize(item.get("trackName"))
    album = normalize(item.get("collectionName"))

    wanted_artist = normalize(query.artist)
    wanted_title = normalize(query.title)
    wanted_album = normalize(query.album)

    score = 0.0
    artist_matches = bool(
        wanted_artist
        and artist
        and (
            wanted_artist == artist
            or wanted_artist in artist
            or artist in wanted_artist
            or token_overlap(wanted_artist, artist) >= 0.6
        )
    )
    title_matches = bool(
        wanted_title
        and title
        and (wanted_title == title or wanted_title in title or title in wanted_title)
    )

    if wanted_artist and not artist_matches:
        score -= 80

    if wanted_title and wanted_title == title:
        score += 55
    elif title_matches:
        score += 35

    if wanted_artist and wanted_artist == artist:
        score += 35
    elif artist_matches:
        score += 20

    if wanted_album:
        if wanted_album == album:
            score += 10
        elif wanted_album in album or album in wanted_album:
            score += 5

    if query.duration_ms and item.get("trackTimeMillis"):
        delta_seconds = abs(query.duration_ms - int(item["trackTimeMillis"])) / 1000
        if delta_seconds <= 2:
            score += 10
        elif delta_seconds <= 8:
            score += 6
        elif delta_seconds <= 20:
            score += 2

    if not item.get("previewUrl"):
        score -= 100

    return score


def search_itunes(query: TrackQuery, limit: int) -> list[dict[str, Any]]:
    term_variants = [
        " ".join(part for part in [query.artist, query.title, query.album] if part),
        " ".join(part for part in [query.artist, query.title] if part),
        " ".join(part for part in [query.title, query.artist] if part),
        query.title,
    ]
    last_error: RuntimeError | None = None
    seen_terms: set[str] = set()

    for terms in term_variants:
        if not terms or terms in seen_terms:
            continue
        seen_terms.add(terms)
        url = (
            f"{ITUNES_SEARCH_URL}?term={quote_plus(terms)}"
            f"&entity=song&limit={limit}&country={quote_plus(query.country)}"
        )
        try:
            data = fetch_json(url)
        except RuntimeError as error:
            last_error = error
            continue
        results = [item for item in data.get("results", []) if item.get("kind") == "song"]
        if results:
            return results

    if last_error:
        raise last_error
    return []


def safe_slug(value: str) -> str:
    value = normalize(value)
    value = re.sub(r"[^a-z0-9а-яё]+", "-", value).strip("-")
    return value[:90] or "track"


def build_metadata(query: TrackQuery, item: dict[str, Any], score: float, audio_path: Path) -> dict[str, Any]:
    return {
        "query": {
            "artist": query.artist,
            "title": query.title,
            "album": query.album,
            "duration_ms": query.duration_ms,
            "country": query.country,
        },
        "match": {
            "score": score,
            "artist": item.get("artistName"),
            "title": item.get("trackName"),
            "album": item.get("collectionName"),
            "duration_ms": item.get("trackTimeMillis"),
            "itunes_track_id": item.get("trackId"),
            "itunes_track_url": item.get("trackViewUrl"),
            "preview_url": item.get("previewUrl"),
            "artwork_url": item.get("artworkUrl100"),
        },
        "local_preview": str(audio_path),
    }


def find_and_download_preview(
    query: TrackQuery,
    output_dir: Path,
    limit: int = 10,
    min_score: float = 65,
) -> dict[str, Any]:
    results = search_itunes(query, limit)
    if not results:
        raise RuntimeError("No iTunes results found.")

    ranked = sorted(
        ((score_result(query, item), item) for item in results),
        key=lambda pair: pair[0],
        reverse=True,
    )

    score, best = ranked[0]
    if score < min_score:
        candidates = []
        for candidate_score, candidate in ranked[:5]:
            candidates.append(
                f"{candidate_score:5.1f} | {candidate.get('artistName')} - "
                f"{candidate.get('trackName')} [{candidate.get('collectionName')}]"
            )
        raise RuntimeError(
            f"Best match score {score:.1f} is below --min-score {min_score}.\n"
            + "\n".join(candidates)
        )

    preview_url = best.get("previewUrl")
    if not preview_url:
        raise RuntimeError("Best match has no previewUrl.")

    output_dir = output_dir.expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    slug = safe_slug(f"{best.get('artistName', query.artist)}-{best.get('trackName', query.title)}")
    extension = Path(preview_url.split("?", 1)[0]).suffix or ".m4a"
    audio_path = output_dir / f"{slug}{extension}"
    metadata_path = output_dir / f"{slug}.json"

    download(preview_url, audio_path)
    metadata = build_metadata(query, best, score, audio_path)
    metadata_path.write_text(json.dumps(metadata, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return metadata


def run(args: argparse.Namespace) -> int:
    query = TrackQuery(
        artist=args.artist,
        title=args.title,
        album=args.album,
        duration_ms=args.duration_ms,
        country=args.country,
    )

    try:
        metadata = find_and_download_preview(
            query=query,
            output_dir=Path(args.output_dir),
            limit=args.limit,
            min_score=args.min_score,
        )
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        return 2

    print(json.dumps(metadata, indent=2, ensure_ascii=False))
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Find and download a 30-second iTunes music preview for a Spotify-like track query."
    )
    parser.add_argument("--artist", required=True)
    parser.add_argument("--title", required=True)
    parser.add_argument("--album")
    parser.add_argument("--duration-ms", type=int)
    parser.add_argument("--country", default="us")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--min-score", type=float, default=65)
    parser.add_argument("--output-dir", default="previews")
    return parser.parse_args()


if __name__ == "__main__":
    raise SystemExit(run(parse_args()))
