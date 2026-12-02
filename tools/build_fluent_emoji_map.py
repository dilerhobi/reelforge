#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Setup and maintain the local fluentui-emoji 3D PNG collection:

  1. Clone https://github.com/microsoft/fluentui-emoji if not present
  2. Build emoji_char → 3D-PNG mapping and save to emoji_map.json
     (skipped if emoji_map.json already exists)
  3. Delete every file in the clone that is NOT the map file or a mapped PNG,
     leaving a lean asset tree with only what the app uses

Usage:
    venv/bin/python3 tools/build_fluent_emoji_map.py
"""

import glob
import json
import os
import re
import shutil
import subprocess

import emoji as emoji_lib

# ---------------------------------------------------------------------------
# Manual overrides for emoji not yet in the Python emoji library
# (typically Unicode 15.x additions or ZWJ sequences)
# Key: normalised folder name  →  Value: emoji character(s)
# ---------------------------------------------------------------------------

MANUAL_OVERRIDES: dict[str, str] = {
    # Unicode 15.1 (2023)
    "blackbird":                    "\U0001F426\u200D\u2B1B",      # 🐦‍⬛
    "phoenix":                      "\U0001F426\u200D\U0001F525",  # 🐦‍🔥
    "lime":                         "\U0001F34B\u200D\U0001F7E9",  # 🍋‍🟩
    "brown_mushroom":               "\U0001F344\u200D\U0001F7EB",  # 🍄‍🟫
    "head_shaking_horizontally":    "\U0001F642\u200D\u2194\uFE0F",  # 🙂‍↔️
    "head_shaking_vertically":      "\U0001F642\u200D\u2195\uFE0F",  # 🙂‍↕️
    # Unicode 15.0 (2022)
    "shaking_face":                 "\U0001FAE8",  # 🫨
    "pink_heart":                   "\U0001FA77",  # 🩷
    "light_blue_heart":             "\U0001FA75",  # 🩵
    "grey_heart":                   "\U0001FA76",  # 🩶
    "goose":                        "\U0001FABF",  # 🪿
    "moose":                        "\U0001FACE",  # 🫎
    "donkey":                       "\U0001FACF",  # 🫏
    "wing":                         "\U0001FABD",  # 🪽
    "jellyfish":                    "\U0001FABC",  # 🪼
    "hair_pick":                    "\U0001FAAE",  # 🪮
    "folding_hand_fan":             "\U0001FAAD",  # 🪭
    "khanda":                       "\U0001FAAF",  # 🪯
    "flute":                        "\U0001FA88",  # 🪈
    "maracas":                      "\U0001FA87",  # 🪇
    "pea_pod":                      "\U0001FADA",  # 🫛
    "ginger_root":                  "\U0001FADB",  # 🫚
    "wireless":                     "\U0001F6DC",  # 🛜
    "broken_chain":                 "\u26D3\uFE0F\u200D\U0001F4A5",  # ⛓️‍💥
}

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

SCRIPT_DIR   = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR  = os.path.dirname(SCRIPT_DIR)  # project root (one level above tools/)
REPO_DIR     = os.path.join(PROJECT_DIR, "data", "asset", "fluentui-emoji")
ASSETS_DIR   = os.path.join(REPO_DIR, "assets")
OUTPUT_PATH  = os.path.join(REPO_DIR, "emoji_map.json")
FLUENT_REPO_URL = "https://github.com/microsoft/fluentui-emoji.git"

# ---------------------------------------------------------------------------
# Build reverse lookup: normalised_cldr_name → emoji_char
# ---------------------------------------------------------------------------

def _build_cldr_reverse() -> dict[str, str]:
    """
    {normalised_cldr_name: emoji_char}

    The 'en' value in emoji.EMOJI_DATA looks like  ':red_heart:'  (with colons).
    We strip the colons to get the raw key.
    """
    rev: dict[str, str] = {}
    for char, data in emoji_lib.EMOJI_DATA.items():
        en = data.get("en", "").strip(":")
        if en:
            rev[en] = char
        # Also index any aliases
        for alias in data.get("alias", []):
            alias_clean = alias.strip(":")
            if alias_clean and alias_clean not in rev:
                rev[alias_clean] = char
    return rev


def _normalise(folder_name: str) -> str:
    """
    'Red heart'           → 'red_heart'
    'Flag: France'        → 'flag_france'
    'Family: man, woman'  → 'family_man_woman'
    'A button (blood type)' → 'a_button_blood_type'
    """
    s = folder_name.lower()
    s = re.sub(r"[:\(\),]", " ", s)   # punctuation → space
    s = re.sub(r"['\u2019]", "",  s)   # apostrophes → remove
    s = re.sub(r"\s+",       "_", s.strip())
    s = re.sub(r"_+",        "_", s)
    return s


# ---------------------------------------------------------------------------
# Scan folders and match
# ---------------------------------------------------------------------------

def find_3d_png(folder_path: str) -> str | None:
    """
    Return a 3D PNG path for the given emoji folder.
    Checks two known layouts:
      1. {folder}/3D/*_3d.png          (most emoji)
      2. {folder}/Default/3D/*_3d_default.png  (skin-tone variants e.g. pointing hands)
    """
    hits = glob.glob(os.path.join(folder_path, "3D", "*_3d.png"))
    if hits:
        return hits[0]
    hits = glob.glob(os.path.join(folder_path, "Default", "3D", "*_3d_default.png"))
    return hits[0] if hits else None


def build_map(assets_dir: str, cldr_rev: dict[str, str]) -> tuple[dict, list]:
    """
    Returns:
        mapped   – {emoji_char: relative_png_path}
        unmapped – [{"folder": folder_name, "png": relative_png_path_or_null}, ...]
    """
    mapped:   dict[str, str] = {}
    unmapped: list[dict]     = []

    folders = sorted(os.listdir(assets_dir))
    print(f"Scanning {len(folders)} folders…")

    for folder in folders:
        folder_path = os.path.join(assets_dir, folder)
        if not os.path.isdir(folder_path):
            continue

        png_path = find_3d_png(folder_path)
        if png_path is None:
            unmapped.append({"folder": folder, "png": None})
            continue

        # Relative path from project root for portability
        rel_path = os.path.relpath(png_path, PROJECT_DIR)

        key = _normalise(folder)
        char = cldr_rev.get(key)

        if char is None:
            # Try dropping common suffixes/prefixes that differ between libs
            # e.g. fluent has "Medium-light skin tone" but emoji lib uses "medium-light_skin_tone"
            key2 = key.replace("-", "_")
            char = cldr_rev.get(key2)

        if char is None:
            # Fall back to manual overrides for Unicode 15.x / ZWJ sequences
            # not yet indexed by the emoji library
            char = MANUAL_OVERRIDES.get(key) or MANUAL_OVERRIDES.get(key.replace("-", "_"))

        if char is None:
            unmapped.append({"folder": folder, "png": rel_path})
        else:
            mapped[char] = rel_path

    return mapped, unmapped


# ---------------------------------------------------------------------------
# Setup helpers
# ---------------------------------------------------------------------------

def clone_if_needed() -> None:
    """Clone the fluentui-emoji repo if REPO_DIR/assets does not exist."""
    if os.path.isdir(ASSETS_DIR):
        print(f"[clone] assets dir already present — skipping clone")
        return
    print(f"[clone] Cloning {FLUENT_REPO_URL} …")
    os.makedirs(os.path.dirname(REPO_DIR), exist_ok=True)
    subprocess.run(
        ["git", "clone", "--depth", "1", FLUENT_REPO_URL, REPO_DIR],
        check=True,
    )
    print(f"[clone] Done → {REPO_DIR}")


def prune_repo(mapped: dict) -> None:
    """
    Delete every file inside REPO_DIR that is not:
      - OUTPUT_PATH  (emoji_map.json)
      - a mapped PNG  (values in the mapped dict)
    Also removes empty directories and the .git folder afterwards.
    """
    keep: set[str] = {os.path.abspath(OUTPUT_PATH)}
    for rel_path in mapped.values():
        keep.add(os.path.abspath(os.path.join(PROJECT_DIR, rel_path)))

    print(f"\n[prune] Keeping {len(keep)} files, deleting everything else in {REPO_DIR} …")

    # Remove .git first (may have read-only files that os.remove can't handle)
    git_dir = os.path.join(REPO_DIR, ".git")
    if os.path.isdir(git_dir):
        shutil.rmtree(git_dir, ignore_errors=True)
        print(f"[prune] Removed .git/")

    # Delete files not in the keep set
    deleted_files = 0
    for dirpath, _dirnames, filenames in os.walk(REPO_DIR):
        for fname in filenames:
            fpath = os.path.abspath(os.path.join(dirpath, fname))
            if fpath not in keep:
                os.remove(fpath)
                deleted_files += 1

    # Remove empty directories bottom-up (skip REPO_DIR itself)
    removed_dirs = 0
    for dirpath, _dirnames, _filenames in os.walk(REPO_DIR, topdown=False):
        if dirpath == REPO_DIR:
            continue
        try:
            os.rmdir(dirpath)   # only succeeds when directory is empty
            removed_dirs += 1
        except OSError:
            pass

    print(f"[prune] Deleted {deleted_files} files, removed {removed_dirs} empty dirs")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

if __name__ == "__main__":

    # ── Step 1: clone ────────────────────────────────────────────────────────
    clone_if_needed()

    # ── Step 2: build map (skip if already exists) ───────────────────────────
    if os.path.exists(OUTPUT_PATH):
        print(f"\n[map] emoji_map.json already exists — loading existing map")
        with open(OUTPUT_PATH, "r", encoding="utf-8") as f:
            existing = json.load(f)
        mapped   = existing.get("map", {})
        unmapped = existing.get("unmapped_folders", [])
        print(f"[map] {len(mapped)} mapped  |  {len(unmapped)} unmapped")
    else:
        print("\n[map] Building CLDR reverse lookup from emoji library…")
        cldr_rev = _build_cldr_reverse()
        print(f"[map]   {len(cldr_rev)} CLDR entries indexed")

        mapped, unmapped = build_map(ASSETS_DIR, cldr_rev)
        total = len(mapped) + len(unmapped)
        print(f"\n[map] Results:  {len(mapped)} mapped  |  {len(unmapped)} unmapped  "
              f"(out of {total} folders)")

        if unmapped:
            print(f"\n[map] Unmapped ({len(unmapped)}) — add missing keys to MANUAL_OVERRIDES:")
            for entry in unmapped:
                folder = entry["folder"]
                png    = entry["png"]
                key    = _normalise(folder)
                if png:
                    print(f"  ✗  {png}")
                    print(f"       key={key!r}  →  add to MANUAL_OVERRIDES if emoji char is known")
                else:
                    print(f"  ✗  {folder!r}  — no 3D PNG found  (key={key!r})")

        output = {
            "generated_by":  "build_fluent_emoji_map.py",
            "total_folders": total,
            "mapped_count":  len(mapped),
            "unmapped_count": len(unmapped),
            "map":            mapped,
            "unmapped_folders": unmapped,
        }
        os.makedirs(os.path.dirname(OUTPUT_PATH), exist_ok=True)
        with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
            json.dump(output, f, ensure_ascii=False, indent=2)
        print(f"\n[map] Saved → {OUTPUT_PATH}")

    # ── Step 3: prune ────────────────────────────────────────────────────────
    prune_repo(mapped)

    print("\nDone.")
