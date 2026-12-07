"""Navidrome CSV playlist importer.
"""

import csv
import hashlib
import os
import random
import re
import string
import sys
from argparse import ArgumentParser
from typing import Any, Dict

import requests
from fuzzywuzzy import fuzz

# Global config variables
NAVIDROME_URL = os.getenv('NAVIDROME_URL')
NAVIDROME_USER = os.getenv('NAVIDROME_USER')
NAVIDROME_TOKEN = os.getenv('NAVIDROME_TOKEN')
SUBSONIC_CLIENT_NAME = os.getenv('SUBSONIC_CLIENT_NAME', 'Navidrome')

# Subsonic API helpers

def _get_subsonic_auth_params(username, password):
    """Generate authentication parameters for Subsonic API calls."""
    salt = "".join(random.choices(string.ascii_letters + string.digits, k=10))
    token = hashlib.md5((password + salt).encode("utf-8")).hexdigest()
    return {
        "u": username,
        "t": token,
        "s": salt,
        "v": "1.16.1",
        "c": SUBSONIC_CLIENT_NAME,
        "f": "json",
    }


def _make_subsonic_request(endpoint, extra_params=None):
    auth = _get_subsonic_auth_params(NAVIDROME_USER, NAVIDROME_TOKEN)
    params = {**auth, **(extra_params or {})}
    url = f"{NAVIDROME_URL}/rest/{endpoint}"
    try:
        resp = requests.get(url, params=params, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        if data.get("subsonic-response", {}).get("status") == "failed":
            err = data["subsonic-response"].get("error", {}).get("message")
            print(f"ERROR: {endpoint} failed: {err}")
            return None
        return data.get("subsonic-response")
    except requests.exceptions.RequestException as e:
        print(f"ERROR: {url} - {e}")
        return None

# Ping Navidrome

def ping_navidrome():
    print("\n[PING] Testing Navidrome...")
    resp = _make_subsonic_request("ping.view")
    if resp and resp.get("status") == "ok":
        print("[PING] Success")
        return True
    print("[PING] Failure")
    return False

# Search logic

def _search_song_id(display_artist, album_artist, album, title, title_thresh, artist_thresh, album_thresh):
    primary = album_artist or display_artist
    if not title or not primary:
        return None
    query = f"{primary} {title}"
    resp = _make_subsonic_request("search3.view", extra_params={"query": query, "songCount": 20, "albumCount": 0, "artistCount": 0})
    if not resp or "searchResult3" not in resp or "song" not in resp.get("searchResult3", {}):
        return None
    best = None
    best_score = -1.0
    for song in resp["searchResult3"]["song"]:
        nd_title = song.get("title", "").lower().strip()
        nd_artist = song.get("artist", "").lower().strip()
        nd_album = song.get("album", "").lower().strip()
        title_score = fuzz.ratio(title.lower(), nd_title)
        artist_score = fuzz.partial_ratio(primary.lower(), nd_artist)
        album_score = fuzz.ratio(album.lower(), nd_album)
        if title_score < title_thresh or artist_score < artist_thresh:
            continue
        score = artist_score * 0.4 + title_score * 0.4 + album_score * 0.2
        if score > best_score:
            best_score, best = score, song.get("id")
    return best

# Playlist helpers

def get_or_create_playlist(name: str):
    resp = _make_subsonic_request("getPlaylists.view")
    if resp and "playlists" in resp and "playlist" in resp["playlists"]:
        for pl in resp["playlists"]["playlist"]:
            if pl.get("name") == name:
                return pl.get("id")
    create = _make_subsonic_request("createPlaylist.view", extra_params={"name": name})
    if create and "playlist" in create:
        return create["playlist"].get("id")
    return None


def add_songs_to_playlist(playlist_id: str, song_ids):
    if not song_ids:
        print("\n[PLAYLIST] Nothing to add")
        return False
    resp = _make_subsonic_request("updatePlaylist.view", extra_params={"playlistId": playlist_id, "songIdToAdd": song_ids})
    if resp and resp.get("status") == "ok":
        print("[PLAYLIST] Added")
        return True
    print("[PLAYLIST] Failed")
    return False

# Text helpers

def clean_text(text: str) -> str:
    if not text:
        return ""
    text = re.sub(r"\.(mp3|flac|m4a|ogg|wav|aiff|wma|aac|alac|ape|dsf)$", "", text, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", text).strip()


def advanced_clean_title(title: str, artist: str) -> str:
    if not title:
        return ""
    t = re.sub(r"[.,;:\-?!]+", " ", title)
    t = re.sub(r"(^|\s)[a-zA-Z]?\d+[\s.-]+", " ", t, flags=re.IGNORECASE)
    t = re.sub(r"\[.*?\]|\(.*?\)|\{.*?\}", "", t)
    if artist:
        t = re.sub(r"\b" + re.escape(artist) + r"\b", "", t, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", t).strip()

# CSV loader

def load_songs_from_csv(path: str):
    print(f"\n[CSV] Loading: {path}")
    if not os.path.exists(path):
        print(f"[CSV] ERROR: {path} missing")
        return []
    result = []
    try:
        with open(path, mode="r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            for i, row in enumerate(reader, 2):
                data = {
                    "title": row.get("Track", ""),
                    "artist": row.get("Artist", ""),
                    "album_artist": row.get("Album Artist", ""),
                    "album": row.get("Album", ""),
                }
                if not data["title"] or not data["artist"]:
                    print(f"[CSV] Skip row {i}")
                    continue
                result.append(data)
    except Exception as e:
        print(f"[CSV] ERROR: {e}")
    print(f"[CSV] Loaded {len(result)} items")
    return result

# Configuration builder

def build_config_from_args() -> Dict[str, Any]:
    parser = ArgumentParser(description="Import CSV into Navidrome")
    parser.add_argument("csv_path", metavar="CSV", nargs="+", help="Paths to CSV files")
    parser.add_argument("-n", "--playlistname", help="Target playlist", default=os.getenv("DEFAULT_PLAYLIST_NAME", "My Imported Playlist"))
    parser.add_argument("-t", "--titlematch", type=int, help="Title threshold", default=int(os.getenv("DEFAULT_FUZZY_TITLE_THRESHOLD", "70")))
    parser.add_argument("-a", "--artistmatch", type=int, help="Artist threshold", default=int(os.getenv("DEFAULT_FUZZY_ARTIST_THRESHOLD", "70")))
    parser.add_argument("-A", "--albummatch", type=int, help="Album threshold", default=int(os.getenv("DEFAULT_FUZZY_ALBUM_THRESHOLD", "70")))
    parser.add_argument("-c", "--cleantitle", action="store_true", help="Enable title cleaning")
    parser.add_argument("-U", "--url", help="Navidrome URL", default=os.getenv("NAVIDROME_URL"))
    parser.add_argument("-u", "--user", help="Navidrome user", default=os.getenv("NAVIDROME_USER"))
    parser.add_argument("-k", "--password", help="Navidrome password/token", default=os.getenv("NAVIDROME_TOKEN"))
    args = parser.parse_args()
    return {
        "NAVIDROME_URL": args.url,
        "NAVIDROME_USER": args.user,
        "NAVIDROME_TOKEN": args.password,
        "CSV_FILE_PATHS": args.csv_path,
        "SUBSONIC_CLIENT_NAME": os.getenv("SUBSONIC_CLIENT_NAME", "Navidrome"),
        "PLAYLIST_NAME": args.playlistname,
        "TITLE_THRESHOLD": args.titlematch,
        "ARTIST_THRESHOLD": args.artistmatch,
        "ALBUM_THRESHOLD": args.albummatch,
        "ADVANCED_CLEAN": args.cleantitle,
    }

# Entrypoint

def main():
    cfg = build_config_from_args()
    global NAVIDROME_URL, NAVIDROME_USER, NAVIDROME_TOKEN, SUBSONIC_CLIENT_NAME
    NAVIDROME_URL = cfg["NAVIDROME_URL"]
    NAVIDROME_USER = cfg["NAVIDROME_USER"]
    NAVIDROME_TOKEN = cfg["NAVIDROME_TOKEN"]
    SUBSONIC_CLIENT_NAME = cfg["SUBSONIC_CLIENT_NAME"]

    if not ping_navidrome():
        sys.exit(1)
    playlist_id = get_or_create_playlist(cfg["PLAYLIST_NAME"])
    if not playlist_id:
        print("CRITICAL: failed to get/create playlist")
        sys.exit(1)
    all_files = []
    for p in cfg["CSV_FILE_PATHS"]:
        all_files.extend(load_songs_from_csv(p))
    if not all_files:
        print("CRITICAL: no songs loaded")
        sys.exit(1)
    matched = []
    unmatched = []
    for song in all_files:
        title = clean_text(song["title"])
        artist = clean_text(song["artist"])
        album = clean_text(song["album"])
        album_art = clean_text(song.get("album_artist", "")) or artist
        if cfg["ADVANCED_CLEAN"]:
            title = advanced_clean_title(title, artist)
        song_id = _search_song_id(artist, album_art, album, title, cfg["TITLE_THRESHOLD"], cfg["ARTIST_THRESHOLD"], cfg["ALBUM_THRESHOLD"])
        if song_id:
            matched.append(song_id)
        else:
            unmatched.append(f"{artist} – {title}")
    add_songs_to_playlist(playlist_id, matched)
    if unmatched:
        print("\n--- Unmatched ---")
        for u in unmatched:
            print(u)
    print("\nImport finished")

if __name__ == "__main__":
    main()
