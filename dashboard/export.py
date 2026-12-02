#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Dashboard dışa aktarımı: DB'yi okuyup statik siteyi dist/ altına yazar (Cloudflare Pages'e deploy edilir).

Kullanım: python dashboard/export.py   →  dist/{index.html,app.js,style.css,logo.png,data.json}
"""
import json
import os
import re
import shutil
import sqlite3
from datetime import datetime

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SCRIPT_DIR)
DB_PATH = os.path.join(PROJECT_DIR, "data", "media_schedule.db")
LOGO_PATH = os.path.join(PROJECT_DIR, "data", "asset", "realforge.png")
OUT_DIR = os.path.join(PROJECT_DIR, "dist")

PIPELINE_ORDER = ["PENDING", "TRANSCRIPTED", "LONG_ANALYZED", "READY", "BANK", "PUBLISHED",
                  "UPLOAD_FAILED", "FILE_MISSING", "ANALYSIS_FAILED", "ERROR", "UNKNOWN"]


def build_payload():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    rows_raw = conn.execute("""
        SELECT media_id, download_timestamp, viral_score, post_slot, post_status, notification
        FROM media_items
        ORDER BY download_timestamp DESC, media_id ASC
    """).fetchall()
    conn.close()

    rows = []
    for r in rows_raw:
        row = dict(r)
        row["is_short"] = bool(re.search(r"_sh\d+$", row["media_id"]))
        row["type_label"] = "🎬 Short" if row["is_short"] else "📹 Long"
        ts = row.get("download_timestamp")
        row["downloaded_at"] = datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M") if ts else None
        rows.append(row)

    counts = {}
    for r in rows:
        s = r["post_status"] or "UNKNOWN"
        counts[s] = counts.get(s, 0) + 1
    stats = {k: counts.get(k, 0) for k in PIPELINE_ORDER}
    stats.update({k: v for k, v in counts.items() if k not in stats})

    return {"rows": rows, "stats": stats, "total": len(rows),
            "last_updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    for name in ("index.html", "app.js", "style.css"):
        shutil.copy(os.path.join(SCRIPT_DIR, name), OUT_DIR)
    shutil.copy(LOGO_PATH, os.path.join(OUT_DIR, "logo.png"))
    payload = build_payload()
    with open(os.path.join(OUT_DIR, "data.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    print(f"dashboard: {payload['total']} kayıt → {OUT_DIR}")


if __name__ == "__main__":
    main()
