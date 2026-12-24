"""TMDB requests and on-disk artwork; persistence belongs to the library."""

import os
import re
import tempfile
from pathlib import Path

import httpx

import config

API_URL = "https://api.themoviedb.org/3"
IMAGE_URL = "https://image.tmdb.org/t/p"
WIDTHS = {
    "poster": "w500",
    "backdrop": "w1280",
    "logo": "w500",
    "profile": "w185",
    "still": "w1280",
    "candidate": "w342",
}


def client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        headers={"Authorization": f"Bearer {config.TMDB_TOKEN}"},
        timeout=10,
    )


async def search(client: httpx.AsyncClient, kind: str, query: str, year: int | None = None) -> list[dict]:
    endpoint = "tv" if kind == "show" else "movie"
    params = {"query": query, "language": config.TMDB_LANGUAGE}
    if year is not None:
        params["first_air_date_year" if kind == "show" else "year"] = str(year)
    response = await client.get(f"{API_URL}/search/{endpoint}", params=params)
    response.raise_for_status()
    return response.json()["results"]


async def best_match(client: httpx.AsyncClient, kind: str, title: str, year: int | None) -> dict | None:
    if kind == "movie":
        results = await search(client, kind, title, year)
        return results[0] if results else None
    # The year in a show's name may be its season's, and TMDB leaves a country out of a name.
    country = re.sub(r" (?:US|UK)$", "", title, flags=re.IGNORECASE)
    for query, first_aired in dict.fromkeys(((title, year), (title, None), (country, year), (country, None))):
        if results := await search(client, kind, query, first_aired):
            return results[0]
    return None


async def season(client: httpx.AsyncClient, tmdb_id: int, number: int) -> dict:
    """A season with its episodes and its own cast; empty when TMDB has no such season."""
    response = await client.get(
        f"{API_URL}/tv/{tmdb_id}/season/{number}",
        params={"language": config.TMDB_LANGUAGE, "append_to_response": "credits"},
    )
    if response.status_code == 404:
        return {}
    response.raise_for_status()
    return response.json()


def as_season(show: dict, season: dict) -> dict:
    """A show's details with what is the season's own over them: its poster, overview, first air date and cast."""
    credits = season.get("credits") or {}
    own = {
        "poster_path": season.get("poster_path"),
        "overview": season.get("overview"),
        "first_air_date": season.get("air_date"),
        "credits": credits if credits.get("cast") else None,
    }
    return show | {key: value for key, value in own.items() if value}


async def details(client: httpx.AsyncClient, kind: str, tmdb_id: int) -> dict:
    endpoint = "tv" if kind == "show" else "movie"
    response = await client.get(
        f"{API_URL}/{endpoint}/{tmdb_id}",
        params={
            "language": config.TMDB_LANGUAGE,
            "append_to_response": "credits,images," + ("content_ratings" if kind == "show" else "release_dates"),
            "include_image_language": "en,null",
        },
    )
    response.raise_for_status()
    return response.json()


def parse_details(kind: str, data: dict) -> dict:
    credits = data.get("credits") or {}
    if kind == "show":
        crew = [_person(person, job="Creator") for person in data.get("created_by", [])][:3]
        runtime = next((value for value in data.get("episode_run_time", []) if value), None)
        ratings = (data.get("content_ratings") or {}).get("results", [])
        certification = next(
            (row["rating"] for row in ratings if row["iso_3166_1"] == "GB" and row.get("rating")), None
        )
    else:
        directors = [person for person in credits.get("crew", []) if person.get("job") == "Director"]
        crew = [_person(person, job="Director") for person in directors][:3]
        runtime = data.get("runtime") or None
        ratings = (data.get("release_dates") or {}).get("results", [])
        certification = next(
            (
                release["certification"]
                for row in ratings
                if row["iso_3166_1"] == "GB"
                for release in row.get("release_dates", [])
                if release.get("certification")
            ),
            None,
        )
    logos = (data.get("images") or {}).get("logos", [])
    logo = next(
        (
            logo["file_path"]
            for language in ("en", None)
            for logo in logos
            if logo.get("iso_639_1") == language and logo.get("file_path")
        ),
        None,
    )
    cast = sorted(credits.get("cast", []), key=lambda person: person.get("order", 0))[:12]
    return {
        "logo_path": logo,
        "language": data.get("original_language"),
        "runtime": runtime,
        "certification": certification,
        "genres": [genre["name"] for genre in data.get("genres", [])],
        "crew": crew,
        "cast": [_person(person, character=person.get("character") or "") for person in cast],
    }


def _person(person: dict, **role) -> dict:
    return {"personId": person["id"], "name": person["name"], **role, "profile_path": person.get("profile_path")}


def art_path(kind: str, source: str) -> Path:
    """Where an image is kept. TMDB's own name and the width make the file's, so another match, season or width is
    another file."""
    return config.DATA_DIR / "art" / f"{WIDTHS[kind]}-{Path(source).name}"


def art(kind: str, source: str | None) -> Path | None:
    """The image, once it has been fetched."""
    path = art_path(kind, source) if source else None
    return path if path and path.is_file() else None


async def fetch_art(client: httpx.AsyncClient, kind: str, source: str) -> None:
    target = art_path(kind, source)
    response = await client.get(f"{IMAGE_URL}/{WIDTHS[kind]}{source}")
    response.raise_for_status()
    target.parent.mkdir(parents=True, exist_ok=True)
    # Replace atomically so a simultaneous art request cannot see a partial image.
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".", delete=False) as temporary:
        temporary_path = Path(temporary.name)
        try:
            temporary.write(response.content)
            temporary.close()
            os.replace(temporary_path, target)
        finally:
            temporary_path.unlink(missing_ok=True)
