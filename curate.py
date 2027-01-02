#!/usr/bin/env python3
"""
Curated IPTV Playlist + XMLTV EPG Generator
-------------------------------------------
Fetches public/free-to-air channels from iptv-org and public XMLTV guides
(e.g. epgshare01), filters by country and category, matches channels to EPG IDs,
optionally validates stream liveness, and outputs:
  - output/playlist.m3u
  - output/guide.xml
  - output/guide.xml.gz
  - output/report.txt

Zero external dependencies (Python 3.9+ standard library only).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import gzip
import hashlib
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"


# ---------------------------------------------------------------------------
# HTTP + Caching helpers
# ---------------------------------------------------------------------------

def fetch_url(url: str, cache_dir: Path, ttl_hours: float, refresh: bool = False, timeout: int = 30) -> Path:
    """Download URL to a cached file if missing or expired. Returns local Path."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    ext = ".xml.gz" if url.endswith(".xml.gz") else Path(url.split("?")[0]).suffix or ".dat"
    cached_path = cache_dir / f"{key}{ext}"

    if not refresh and cached_path.exists():
        age_hours = (time.time() - cached_path.stat().st_mtime) / 3600.0
        if age_hours < ttl_hours:
            print(f"  [cache] {url} ({age_hours:.1f}h old)")
            return cached_path

    print(f"  [fetch] {url}")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    tmp_path = cached_path.with_suffix(cached_path.suffix + ".tmp")
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(tmp_path, "wb") as out:
        shutil.copyfileobj(resp, out)
    tmp_path.replace(cached_path)
    return cached_path


def load_json_url(url: str, cache_dir: Path, ttl_hours: float, refresh: bool = False) -> Any:
    path = fetch_url(url, cache_dir, ttl_hours, refresh=refresh)
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def parse_m3u_entries(path: Path) -> list[dict[str, str]]:
    """Parse an M3U/M3U8 file into a list of channel dicts."""
    entries: list[dict[str, str]] = []
    cur: dict[str, str] | None = None
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        for raw in f:
            line = raw.strip()
            if not line:
                continue
            if line.startswith("#EXTINF:"):
                m_id = re.search(r'tvg-id="([^"]*)"', line)
                m_name = re.search(r'tvg-name="([^"]*)"', line)
                m_logo = re.search(r'tvg-logo="([^"]*)"', line)
                m_grp = re.search(r'group-title="([^"]*)"', line)
                m_disp = line.rsplit(",", 1)[1] if "," in line else ""
                name = m_disp.strip() or (m_name.group(1) if m_name else "").strip()
                # Strip Free-TV status symbols like Ⓢ Ⓣ Ⓨ
                name = re.sub(r"\s*[ⓈⓉⓎⓍ]+\s*$", "", name).strip()
                cur = {
                    "tvg_id": m_id.group(1).strip() if m_id else "",
                    "name": name,
                    "logo": m_logo.group(1).strip() if m_logo else "",
                    "source_group": m_grp.group(1).strip() if m_grp else "",
                    "user_agent": "",
                    "referrer": "",
                }
            elif line.startswith("#EXTVLCOPT:http-user-agent=") and cur is not None:
                cur["user_agent"] = line.split("=", 1)[1].strip()
            elif line.startswith("#EXTVLCOPT:http-referrer=") and cur is not None:
                cur["referrer"] = line.split("=", 1)[1].strip()
            elif line.startswith(("http://", "https://")) and cur is not None:
                cur["url"] = line
                entries.append(cur)
                cur = None
    return entries


# ---------------------------------------------------------------------------
# Normalization & Matching helpers
# ---------------------------------------------------------------------------

STRIP_TOKENS_RE = re.compile(
    r"\b(hd|fhd|uhd|4k|sd|tv|channel|ch|live|stream|plus|east|west|uk|us|usa|al|albania|kosovo|english|shqip)\b",
    re.IGNORECASE,
)
NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def normalize_name(name: str, aggressive: bool = False) -> str:
    s = name.lower().strip()
    # Replace common symbols
    s = s.replace("&", "and").replace("+", "plus")
    if aggressive:
        s = STRIP_TOKENS_RE.sub(" ", s)
    s = NON_ALNUM_RE.sub("", s)
    return s


def quality_rank(stream: dict[str, Any]) -> int:
    """Return numeric score for stream quality (higher is better)."""
    q = str(stream.get("quality") or "").lower()
    m = re.search(r"(\d{3,4})p", q)
    if m:
        return int(m.group(1))
    return 0


def check_stream_alive(stream: dict[str, Any], timeout: float = 5.0) -> bool:
    """Quick HTTP HEAD/GET probe to verify a stream URL responds with 2xx/3xx."""
    url = stream.get("url", "")
    if not url.startswith(("http://", "https://")):
        return False
    headers = {"User-Agent": stream.get("user_agent") or USER_AGENT}
    if stream.get("referrer") or stream.get("http_referrer"):
        headers["Referer"] = stream.get("referrer") or stream.get("http_referrer")
    for method in ("HEAD", "GET"):
        req = urllib.request.Request(url, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return 200 <= resp.status < 400
        except urllib.error.HTTPError as e:
            if method == "HEAD" and e.code in (400, 403, 404, 405, 501):
                continue
            return False
        except Exception:
            return False
    return False


# ---------------------------------------------------------------------------
# EPG indexing & pruning
# ---------------------------------------------------------------------------

def open_xml_stream(path: Path):
    if str(path).endswith(".gz"):
        return gzip.open(path, "rb")
    return open(path, "rb")


def index_epg_channels(epg_files: list[tuple[dict[str, Any], Path]]) -> dict[str, Any]:
    """
    Scan <channel> tags from all EPG XML files.
    Returns lookup structures for matching iptv-org channels to EPG channel IDs.
    """
    exact_id_map: dict[str, tuple[str, str]] = {}          # lower(epg_id) -> (epg_id, source_name)
    norm_by_country: dict[str, dict[str, str]] = defaultdict(dict)   # country -> norm_name -> epg_id
    aggr_by_country: dict[str, dict[str, str]] = defaultdict(dict)
    norm_global: dict[str, str] = {}
    epg_channel_meta: dict[str, dict[str, Any]] = {}       # epg_id -> {display_names, icon, source_path}

    for src_cfg, path in epg_files:
        src_name = src_cfg["name"]
        src_countries = src_cfg.get("countries", [])
        count = 0
        try:
            with open_xml_stream(path) as f:
                for event, elem in ET.iterparse(f, events=("end",)):
                    if elem.tag == "channel":
                        ch_id = elem.attrib.get("id", "").strip()
                        if ch_id:
                            count += 1
                            names = [dn.text.strip() for dn in elem.findall("display-name") if dn.text and dn.text.strip()]
                            icon_el = elem.find("icon")
                            icon_url = icon_el.attrib.get("src", "") if icon_el is not None else ""
                            if ch_id not in epg_channel_meta:
                                epg_channel_meta[ch_id] = {
                                    "display_names": names,
                                    "icon": icon_url,
                                    "source_name": src_name,
                                }
                            exact_id_map.setdefault(ch_id.lower(), (ch_id, src_name))
                            # Also index ID prefix before dot (e.g., BBC.One.uk -> bbcone)
                            id_base = ch_id.rsplit(".", 1)[0] if "." in ch_id else ch_id
                            for candidate in names + [id_base]:
                                n1 = normalize_name(candidate, aggressive=False)
                                n2 = normalize_name(candidate, aggressive=True)
                                if n1:
                                    norm_global.setdefault(n1, ch_id)
                                    for c in src_countries:
                                        norm_by_country[c].setdefault(n1, ch_id)
                                if n2 and len(n2) >= 3:
                                    for c in src_countries:
                                        aggr_by_country[c].setdefault(n2, ch_id)
                        elem.clear()
                    elif elem.tag == "programme":
                        elem.clear()
        except Exception as e:
            print(f"  [warn] Failed to index EPG {src_name} ({path}): {e}")
            continue
        print(f"  [epg] Indexed {count:,} channels from {src_name}")

    return {
        "exact_id": exact_id_map,
        "norm_by_country": norm_by_country,
        "aggr_by_country": aggr_by_country,
        "norm_global": norm_global,
        "meta": epg_channel_meta,
    }


def match_epg_id(
    channel: dict[str, Any],
    epg_index: dict[str, Any],
    overrides: dict[str, str],
) -> str | None:
    ch_id = channel["id"]
    if ch_id in overrides:
        return overrides[ch_id]

    exact_id = epg_index["exact_id"]
    # 1. Direct ID match (e.g. "BBCOne.uk" or "CNN.us")
    if ch_id.lower() in exact_id:
        return exact_id[ch_id.lower()][0]

    country = channel.get("country", "")
    candidate_names = [channel.get("name", "")] + list(channel.get("alt_names") or [])
    norm_country = epg_index["norm_by_country"].get(country, {})
    aggr_country = epg_index["aggr_by_country"].get(country, {})
    norm_global = epg_index["norm_global"]

    # 2. Normalized name match within the same country
    for name in candidate_names:
        n1 = normalize_name(name, aggressive=False)
        if n1 and n1 in norm_country:
            return norm_country[n1]

    # 3. Aggressive normalized name match within the same country
    for name in candidate_names:
        n2 = normalize_name(name, aggressive=True)
        if n2 and len(n2) >= 3 and n2 in aggr_country:
            return aggr_country[n2]

    # Do NOT fall back across unrelated countries (prevents e.g. AL News 24 -> India News 24)
    return None


def build_pruned_xmltv(
    epg_files: list[tuple[dict[str, Any], Path]],
    wanted_epg_ids: set[str],
    out_xml: Path,
    out_xml_gz: Path,
) -> tuple[int, int]:
    """
    Stream-parse all EPG XML files and write a single pruned XMLTV file
    containing only channels & programmes for wanted_epg_ids.
    """
    seen_channels: set[str] = set()
    seen_programmes: set[tuple[str, str, str]] = set()
    channel_count = 0
    programme_count = 0

    out_xml.parent.mkdir(parents=True, exist_ok=True)
    with open(out_xml, "wb") as out:
        out.write(b'<?xml version="1.0" encoding="UTF-8"?>\n')
        out.write(b'<!DOCTYPE tv SYSTEM "xmltv.dtd">\n')
        out.write(b'<tv generator-info-name="IPTV-Curator">\n')

        # Pass 1: write <channel> elements first (XMLTV spec requires channels before programmes)
        for src_cfg, path in epg_files:
            try:
                with open_xml_stream(path) as f:
                    for _, elem in ET.iterparse(f, events=("end",)):
                        if elem.tag == "channel":
                            cid = elem.attrib.get("id", "").strip()
                            if cid in wanted_epg_ids and cid not in seen_channels:
                                seen_channels.add(cid)
                                out.write(b"  " + ET.tostring(elem, encoding="utf-8") + b"\n")
                                channel_count += 1
                            elem.clear()
                        elif elem.tag == "programme":
                            elem.clear()
            except Exception as e:
                print(f"  [warn] EPG channel pass failed for {src_cfg['name']}: {e}")

        # Pass 2: stream-write <programme> elements for matched channels
        for src_cfg, path in epg_files:
            try:
                with open_xml_stream(path) as f:
                    for _, elem in ET.iterparse(f, events=("end",)):
                        if elem.tag == "programme":
                            cid = elem.attrib.get("channel", "").strip()
                            if cid in wanted_epg_ids:
                                key = (cid, elem.attrib.get("start", ""), elem.attrib.get("stop", ""))
                                if key not in seen_programmes:
                                    seen_programmes.add(key)
                                    out.write(b"  " + ET.tostring(elem, encoding="utf-8") + b"\n")
                                    programme_count += 1
                            elem.clear()
                        elif elem.tag == "channel":
                            elem.clear()
            except Exception as e:
                print(f"  [warn] EPG programme pass failed for {src_cfg['name']}: {e}")

        out.write(b"</tv>\n")

    with open(out_xml, "rb") as src, gzip.open(out_xml_gz, "wb", compresslevel=6) as dst:
        shutil.copyfileobj(src, dst)

    return channel_count, programme_count


# ---------------------------------------------------------------------------
# M3U writer
# ---------------------------------------------------------------------------

def sanitize_m3u_attr(value: str) -> str:
    return value.replace('"', "'").replace("\n", " ").replace("\r", " ").strip()


def write_m3u(channels: list[dict[str, Any]], out_path: Path, epg_url: str) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="\n") as f:
        header = f'#EXTM3U x-tvg-url="{sanitize_m3u_attr(epg_url)}" url-tvg="{sanitize_m3u_attr(epg_url)}"'
        f.write(header + "\n")
        for ch in channels:
            tvg_id = sanitize_m3u_attr(ch.get("epg_id") or ch["id"])
            tvg_name = sanitize_m3u_attr(ch["name"])
            tvg_logo = sanitize_m3u_attr(ch.get("logo") or "")
            group = sanitize_m3u_attr(ch["group"])
            extinf = (
                f'#EXTINF:-1 tvg-id="{tvg_id}" tvg-name="{tvg_name}" '
                f'tvg-logo="{tvg_logo}" group-title="{group}",{ch["name"]}'
            )
            f.write(extinf + "\n")
            if ch.get("user_agent"):
                f.write(f'#EXTVLCOPT:http-user-agent={ch["user_agent"]}\n')
            if ch.get("referrer"):
                f.write(f'#EXTVLCOPT:http-referrer={ch["referrer"]}\n')
            f.write(ch["url"] + "\n")


# ---------------------------------------------------------------------------
# Main curation pipeline
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description="Build a curated IPTV M3U playlist + pruned XMLTV EPG guide.")
    parser.add_argument("-c", "--config", default="config.json", help="Path to config.json (default: config.json)")
    parser.add_argument("-o", "--output", default="output", help="Output directory (default: output)")
    parser.add_argument("--refresh", action="store_true", help="Ignore cache and re-download all sources")
    parser.add_argument("--check-streams", action="store_true", help="Probe stream URLs and drop offline streams")
    parser.add_argument("--workers", type=int, default=24, help="Concurrent workers for --check-streams (default: 24)")
    parser.add_argument("--epg-url", default="guide.xml.gz", help="EPG URL written into #EXTM3U header (default: guide.xml.gz)")
    parser.add_argument("--skip-epg", action="store_true", help="Skip downloading/building XMLTV EPG (playlist only)")
    args = parser.parse_args()

    script_dir = Path(__file__).resolve().parent
    config_path = Path(args.config) if Path(args.config).is_absolute() else script_dir / args.config
    out_dir = Path(args.output) if Path(args.output).is_absolute() else script_dir / args.output
    cache_dir = script_dir / ".cache"

    with open(config_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    ttl_hours = float(cfg.get("cache_ttl_hours", 6))

    print("1) Fetching iptv-org metadata...")
    api = cfg["iptv_org_api"]
    raw_channels = load_json_url(api["channels"], cache_dir, ttl_hours, refresh=args.refresh)
    raw_streams = load_json_url(api["streams"], cache_dir, ttl_hours, refresh=args.refresh)

    # Logos API is optional fallback in case channels.json omits logo URLs
    logo_by_channel: dict[str, str] = {}
    if api.get("logos"):
        try:
            raw_logos = load_json_url(api["logos"], cache_dir, ttl_hours, refresh=args.refresh)
            for item in raw_logos:
                cid = item.get("channel")
                url = item.get("url")
                if cid and url and cid not in logo_by_channel:
                    logo_by_channel[cid] = url
        except Exception as e:
            print(f"  [warn] Could not load logos.json: {e}")

    # Feeds API provides language codes per channel if needed
    langs_by_channel: dict[str, set[str]] = defaultdict(set)
    need_feeds = bool(
        cfg.get("include_albanian_language_anywhere")
        or cfg.get("english_eu_countries")
        or cfg.get("english_asia_countries")
    )
    if need_feeds and api.get("feeds"):
        try:
            raw_feeds = load_json_url(api["feeds"], cache_dir, ttl_hours, refresh=args.refresh)
            for feed in raw_feeds:
                cid = feed.get("channel")
                for lang in feed.get("languages") or []:
                    if cid:
                        langs_by_channel[cid].add(lang.lower())
        except Exception as e:
            print(f"  [warn] Could not load feeds.json: {e}")

    print(f"  Loaded {len(raw_channels):,} channels and {len(raw_streams):,} streams.")

    # Index best stream per channel
    skip_stream_substrings = [s.lower() for s in cfg.get("skip_stream_substrings", ["pluto.tv", "jmp2.uk/plu-"])]
    streams_by_channel: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for st in raw_streams:
        cid = st.get("channel")
        url = st.get("url")
        if not cid or not url:
            continue
        url_l = url.lower()
        if any(sub in url_l for sub in skip_stream_substrings):
            continue
        status = (st.get("status") or "").lower()
        if status in ("error", "timeout", "offline", "blocked"):
            continue
        streams_by_channel[cid].append(st)

    for cid in streams_by_channel:
        streams_by_channel[cid].sort(key=quality_rank, reverse=True)

    # Build category lookup: raw iptv-org category -> curated group category
    cat_priority: list[str] = list(cfg["categories"].keys())
    raw_cat_to_curated: dict[str, str] = {}
    for curated_cat, raw_cats in cfg["categories"].items():
        for rc in raw_cats:
            raw_cat_to_curated.setdefault(rc.lower(), curated_cat)

    target_countries = set(cfg["countries"])
    english_eu_countries = set(cfg.get("english_eu_countries", []))
    english_asia_countries = set(cfg.get("english_asia_countries", []))
    country_labels = cfg.get("country_labels", {})
    regional_folders: dict[str, str] = cfg.get("regional_folders", {})
    group_mode = cfg.get("group_mode", "region_category")
    include_ids = set(cfg.get("include_channel_ids", []))
    exclude_ids = set(cfg.get("exclude_channel_ids", []))
    stream_overrides: dict[str, str] = cfg.get("stream_overrides", {})
    exclude_patterns = [re.compile(p, re.IGNORECASE) for p in cfg.get("exclude_name_patterns", [])]
    exclude_nsfw = bool(cfg.get("exclude_nsfw", True))
    include_sq = bool(cfg.get("include_albanian_language_anywhere", False))

    crime_re = re.compile(r"\b(crime|murder|forensic|court\s*tv|law\s*&?\s*crime|mystery|first\s*48|detective|cops|cold\s*case|unsolved|true\s*crime)\b", re.IGNORECASE)
    comedy_re = re.compile(r"\b(comedy|sitcom|laugh|failarmy|game\s*show|supermarket\s*sweep|family\s*feud|carol\s*burnett|rifftrax|mst3k|funny|humor)\b", re.IGNORECASE)
    paranormal_re = re.compile(r"\b(ghost\s*hunters?|ghosts\s*are\s*real|paranormal|mysterious\s*worlds|alien\s*nation|ufo)\b", re.IGNORECASE)
    tv_series_in_movies_re = re.compile(
        r"\b(alfred\s*hitchcock|doctor\s*who|dungeons\s*&\s*dragons|lassie|little\s*house|lone\s*ranger|"
        r"rifleman|virginian|charge!|shout!\s*tv|syfy|paramount\s*network|50\s*cent|ebony\s*tv|"
        r"made\s*in\s*hollywood|at\s*the\s*movies|tv\s*series)\b",
        re.IGNORECASE,
    )
    kids_re = re.compile(r"\b(kidsflix|kids|cartoon|nick\s*jr|disney\s*jr|pbs\s*kids)\b", re.IGNORECASE)

    def resolve_group(eff_country: str, c_label: str, cat_name: str, ch_name: str) -> str:
        # Refine generic entertainment/movies into accurate mood buckets
        refined_cat = cat_name
        if refined_cat == "Movies":
            if kids_re.search(ch_name):
                refined_cat = "Kids & Family"
            elif paranormal_re.search(ch_name):
                refined_cat = "Documentaries & Science"
            elif tv_series_in_movies_re.search(ch_name):
                refined_cat = "Drama & Entertainment"
        if refined_cat in ("Drama & Entertainment", "Movies & Entertainment", "Movies"):
            if crime_re.search(ch_name):
                refined_cat = "Crime & Mystery"
            elif comedy_re.search(ch_name):
                refined_cat = "Comedy & Game Shows"
        if group_mode == "topic_first":
            if eff_country in regional_folders:
                return regional_folders[eff_country]
            if c_label in regional_folders:
                return regional_folders[c_label]
            return refined_cat
        return cfg.get("group_format", "{country} | {category}").format(
            country=c_label,
            category=refined_cat,
        )

    print("2) Filtering channels by country & category...")
    candidates: list[dict[str, Any]] = []
    for ch in raw_channels:
        cid = ch.get("id")
        if not cid or cid in exclude_ids:
            continue
        if cid not in streams_by_channel:
            continue
        if exclude_nsfw and ch.get("is_nsfw"):
            continue

        country = ch.get("country") or ""
        ch_langs = langs_by_channel.get(cid, set())
        # Skip Spanish-only feeds in US/CA/UK
        if country in ("US", "CA", "UK") and ch_langs and not (ch_langs & {"eng", "en"}) and bool(ch_langs & {"spa", "es"}):
            continue
        is_sq_lang = include_sq and bool(ch_langs & {"sqi", "alb", "sq"})
        name = ch.get("name") or cid
        is_eng_lang = bool(ch_langs & {"eng", "en"}) or "english" in name.lower()
        is_english_eu = country in english_eu_countries and (country == "IE" or is_eng_lang)
        is_english_asia = country in english_asia_countries and is_eng_lang
        if (
            cid not in include_ids
            and country not in target_countries
            and not is_sq_lang
            and not is_english_eu
            and not is_english_asia
        ):
            continue

        if cid not in include_ids and any(pat.search(name) for pat in exclude_patterns):
            continue

        ch_cats = [c.lower() for c in (ch.get("categories") or [])]
        matched_curated_cat = None
        # Pick the highest-priority curated category matching this channel
        for c_cat in cat_priority:
            allowed_raw = {r.lower() for r in cfg["categories"][c_cat]}
            if any(rc in allowed_raw for rc in ch_cats):
                matched_curated_cat = c_cat
                break

        # For Albanian channels (fewer streams overall), allow uncategorized channels into Movies & Entertainment
        if country in target_countries:
            effective_country = country
        elif is_english_eu:
            effective_country = "EU"
        elif is_english_asia:
            effective_country = "IN" if country == "IN" else "ASIA"
        elif is_sq_lang:
            effective_country = "AL"
        else:
            effective_country = country
        if not matched_curated_cat:
            if cid in include_ids or effective_country in ("AL", "XK"):
                matched_curated_cat = "Movies & Entertainment"
            else:
                continue

        country_label = country_labels.get(effective_country, effective_country or "INT")
        group_title = resolve_group(effective_country, country_label, matched_curated_cat, name)

        channel_streams = list(streams_by_channel[cid])
        if cid in stream_overrides:
            ov_url = stream_overrides[cid]
            matched = [s for s in channel_streams if s.get("url") == ov_url]
            if matched:
                channel_streams = matched + [s for s in channel_streams if s.get("url") != ov_url]
            else:
                channel_streams = [{"url": ov_url, "quality": "override"}] + channel_streams

        best_stream = channel_streams[0]
        candidates.append({
            "id": cid,
            "name": name,
            "alt_names": ch.get("alt_names") or [],
            "country": effective_country,
            "country_label": country_label,
            "category": matched_curated_cat,
            "group": group_title,
            "logo": ch.get("logo") or logo_by_channel.get(cid, ""),
            "url": best_stream["url"],
            "quality": best_stream.get("quality") or "",
            "quality_rank": quality_rank(best_stream),
            "user_agent": best_stream.get("user_agent") or "",
            "referrer": best_stream.get("referrer") or best_stream.get("http_referrer") or "",
            "all_streams": channel_streams,
            "epg_id": None,
        })

    # Add any user-defined custom channels from config.json
    for custom in cfg.get("custom_channels", []):
        candidates.append({
            "id": custom.get("id") or normalize_name(custom["name"]),
            "name": custom["name"],
            "alt_names": [],
            "country": custom.get("country", "US"),
            "country_label": custom.get("country_label", custom.get("country", "US")),
            "category": custom.get("category", "Movies & Entertainment"),
            "group": custom.get("group") or f'{custom.get("country_label", "Custom")} | {custom.get("category", "General")}',
            "logo": custom.get("logo", ""),
            "url": custom["url"],
            "quality": custom.get("quality", ""),
            "quality_rank": 9999,
            "user_agent": custom.get("user_agent", ""),
            "referrer": custom.get("referrer", ""),
            "all_streams": [{"url": custom["url"]}],
            "epg_id": custom.get("epg_id"),
            "is_custom": True,
        })

    # Add channels from any extra M3U sources (e.g. Roku Channel, Free-TV, Xumo, LocalNow, LG) with deduplication
    existing_keys = {(c["country_label"], normalize_name(c["name"])) for c in candidates}
    exclude_urls = set(cfg.get("exclude_urls", []))
    for m3u_src in cfg.get("extra_m3u_sources", []):
        src_name = m3u_src.get("name", "ExtraM3U")
        try:
            m3u_path = fetch_url(m3u_src["url"], cache_dir, ttl_hours, refresh=args.refresh, timeout=30)
            entries = parse_m3u_entries(m3u_path)
        except Exception as e:
            print(f"  [warn] Could not load extra M3U {src_name}: {e}")
            continue
        src_country = m3u_src.get("country", "US")
        src_label = m3u_src.get("country_label", country_labels.get(src_country, src_country))
        cat_map = {k.lower(): v for k, v in (m3u_src.get("category_map") or {}).items()}
        skip_grps = {g.lower() for g in (m3u_src.get("skip_groups") or [])}
        default_cat = m3u_src.get("default_category")
        strip_nums = bool(m3u_src.get("strip_leading_numbers", False))
        skip_url_pats = ("youtube.com", "youtu.be", "twitch.tv")
        added_n = 0
        for e in entries:
            if e["url"] in exclude_urls:
                continue
            url_l = e["url"].lower()
            if any(p in url_l for p in skip_url_pats) or any(sub in url_l for sub in skip_stream_substrings):
                continue
            name = re.sub(r"^\d{2,4}\s+", "", e["name"]).strip() if strip_nums else e["name"]
            if not name or any(pat.search(name) for pat in exclude_patterns):
                continue
            sgrp = e["source_group"].lower()
            if sgrp in skip_grps:
                continue
            mapped_cat = cat_map.get(sgrp, default_cat)
            if not mapped_cat:
                continue
            dedup_key = (src_label, normalize_name(name))
            if dedup_key in existing_keys:
                continue
            existing_keys.add(dedup_key)
            group_title = resolve_group(src_country, src_label, mapped_cat, name)
            candidates.append({
                "id": e["tvg_id"] or f"{normalize_name(src_name)}_{normalize_name(name)}",
                "name": name,
                "alt_names": [],
                "country": src_country,
                "country_label": src_label,
                "category": mapped_cat,
                "group": group_title,
                "logo": e["logo"],
                "url": e["url"],
                "quality": "1080p",
                "quality_rank": 1080,
                "user_agent": e["user_agent"],
                "referrer": e["referrer"],
                "all_streams": [{"url": e["url"], "user_agent": e["user_agent"], "referrer": e["referrer"]}],
                "epg_id": None,
                "is_extra_m3u": True,
                "allow_without_epg": bool(m3u_src.get("allow_without_epg", False)),
                "skip_liveness_check": bool(m3u_src.get("skip_liveness_check", False)),
            })
            added_n += 1
        print(f"  [m3u] Added {added_n} unique channels from {src_name}")

    print(f"  Matched {len(candidates):,} candidate channels before EPG/liveness curation.")

    # 3) Download & index EPG sources
    epg_files: list[tuple[dict[str, Any], Path]] = []
    epg_index: dict[str, Any] | None = None
    if not args.skip_epg:
        print("3) Fetching & indexing EPG sources...")
        for src in cfg.get("epg_sources", []):
            try:
                p = fetch_url(src["url"], cache_dir, ttl_hours, refresh=args.refresh, timeout=60)
                epg_files.append((src, p))
            except Exception as e:
                print(f"  [warn] Could not download EPG {src['name']}: {e}")
        if epg_files:
            epg_index = index_epg_channels(epg_files)

    # Match EPG IDs
    overrides = cfg.get("epg_overrides", {})
    if epg_index:
        for ch in candidates:
            if not ch.get("epg_id"):
                ch["epg_id"] = match_epg_id(ch, epg_index, overrides)
            # Fill in logo from EPG if missing
            if not ch["logo"] and ch["epg_id"] and ch["epg_id"] in epg_index["meta"]:
                ch["logo"] = epg_index["meta"][ch["epg_id"]].get("icon", "")

    # Optional: filter to only channels with EPG (always keep explicit custom_channels or allow_without_epg)
    if cfg.get("only_with_epg") and not args.skip_epg:
        candidates = [c for c in candidates if c.get("epg_id") or c.get("is_custom") or c.get("allow_without_epg")]

    # Group, sort (prefer EPG match + higher quality + alphabetical), and cap per group
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for ch in candidates:
        grouped[ch["group"]].append(ch)

    prefer_epg = bool(cfg.get("prefer_with_epg", True))
    max_per_group = int(cfg.get("max_channels_per_group", 0) or 0)

    # Order groups cleanly: explicit group_order if set, else region order -> category order
    explicit_group_order: list[str] = list(cfg.get("group_order") or [])
    country_order = list(cfg.get("region_order") or [])
    if not country_order:
        for c in list(cfg["countries"]) + list(country_labels.values()):
            lbl = country_labels.get(c, c)
            if lbl not in country_order:
                country_order.append(lbl)

    def group_sort_key(group_name: str) -> tuple[int, int, str]:
        if explicit_group_order:
            idx = explicit_group_order.index(group_name) if group_name in explicit_group_order else 999
            return (idx, 0, group_name)
        parts = [p.strip() for p in group_name.split("|", 1)]
        c_idx = country_order.index(parts[0]) if parts[0] in country_order else 999
        cat_idx = cat_priority.index(parts[1]) if len(parts) > 1 and parts[1] in cat_priority else 999
        return (c_idx, cat_idx, group_name)

    curated: list[dict[str, Any]] = []
    for group_name in sorted(grouped.keys(), key=group_sort_key):
        items = grouped[group_name]
        items.sort(
            key=lambda x: (
                0 if x.get("is_custom") else 1,
                0 if (prefer_epg and x.get("epg_id")) else 1,
                -x["quality_rank"],
                x["name"].lower(),
            )
        )
        if max_per_group > 0:
            items = items[:max_per_group]
        curated.extend(items)

    # 4) Optional live stream health check
    if args.check_streams:
        print(f"4) Checking stream liveness for {len(curated)} channels ({args.workers} workers)...")

        def probe_channel(ch: dict[str, Any]) -> dict[str, Any] | None:
            if ch.get("skip_liveness_check"):
                return ch
            for st in ch["all_streams"][:3]:
                if check_stream_alive(st):
                    ch["url"] = st["url"]
                    ch["user_agent"] = st.get("user_agent") or ""
                    ch["referrer"] = st.get("referrer") or st.get("http_referrer") or ""
                    return ch
            return None

        alive: list[dict[str, Any]] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            for result in pool.map(probe_channel, curated):
                if result is not None:
                    alive.append(result)
        dropped = len(curated) - len(alive)
        print(f"  Kept {len(alive)} live channels (dropped {dropped} offline/unreachable).")
        curated = alive

    # 5) Write M3U playlist
    out_m3u = out_dir / "playlist.m3u"
    write_m3u(curated, out_m3u, epg_url=args.epg_url)
    print(f"5) Wrote playlist: {out_m3u} ({len(curated)} channels)")

    # 6) Write pruned XMLTV EPG
    wanted_epg_ids = {ch["epg_id"] for ch in curated if ch.get("epg_id")}
    epg_ch_count, epg_prog_count = 0, 0
    out_xml = out_dir / "guide.xml"
    out_xml_gz = out_dir / "guide.xml.gz"
    if not args.skip_epg and epg_files and wanted_epg_ids:
        print(f"6) Building pruned XMLTV guide for {len(wanted_epg_ids)} matched EPG channels...")
        epg_ch_count, epg_prog_count = build_pruned_xmltv(epg_files, wanted_epg_ids, out_xml, out_xml_gz)
        print(f"  Wrote {out_xml} & {out_xml_gz} ({epg_ch_count} channels, {epg_prog_count:,} programmes)")
    elif not args.skip_epg:
        print("6) Skipped XMLTV build (no EPG matches found).")

    # 7) Write summary report
    report_lines = [
        "IPTV Curator Summary Report",
        "===========================",
        f"Total curated channels : {len(curated)}",
        f"Channels with EPG match: {sum(1 for c in curated if c.get('epg_id'))}",
        f"XMLTV channels written : {epg_ch_count}",
        f"XMLTV programmes       : {epg_prog_count:,}",
        "",
        "Breakdown by Group:",
    ]
    by_group: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for c in curated:
        by_group[c["group"]].append(c)
    for g in sorted(by_group.keys(), key=group_sort_key):
        items = by_group[g]
        epg_n = sum(1 for x in items if x.get("epg_id"))
        report_lines.append(f"  - {g:<32} {len(items):>3} channels ({epg_n} with EPG)")

    unmatched = [c for c in curated if not c.get("epg_id")]
    if unmatched:
        report_lines.append("")
        report_lines.append(f"Sample Unmatched Channels ({len(unmatched)} total — add to epg_overrides in config.json if needed):")
        for c in unmatched[:30]:
            report_lines.append(f"  - [{c['country_label']}] {c['name']} (id: {c['id']})")

    report_text = "\n".join(report_lines) + "\n"
    out_report = out_dir / "report.txt"
    out_report.write_text(report_text, encoding="utf-8")
    print("\n" + report_text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
