#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CI durum senkronu: Cloudflare R2 <-> runner.

R2'de (bucket reelforge-state, prefix STATE_PREFIX, varsayılan "prod/") tutulanlar:
  media_schedule.db     SQLite veritabanı
  ig_token.txt          Instagram uzun ömürlü token (haftalık yenilenir)
  assets/<kök_id>.tgz   Henüz yayınlanmamış (BANK/READY/bekleyen) videoların dosyaları
  backups/              Son 10 DB yedeği

Kullanım:
  python ci/state.py pull [--init-empty]   # R2 -> runner (.state_ok işaretini koyar)
  python ci/state.py push                  # runner -> R2 (işaret yoksa HİÇBİR ŞEY yazmaz)
  python ci/state.py refresh-ig            # Instagram token'ını yenile, R2'ye yaz
  python ci/state.py seed                  # SEED_DB_GZ_B64 (gzip+base64 SQLite) -> R2 (zaten DB varsa reddeder)

Gerekli env: CLOUDFLARE_API_TOKEN, CLOUDFLARE_ACCOUNT_ID (R2 S3 anahtarları token'dan türetilir).
"""
import datetime
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(ROOT, "data", "media_schedule.db")
FILES_DIR = os.path.join(ROOT, "data", "files")
TEMP_DIR = os.path.join(ROOT, "data", "temp")
ENV_PATH = os.path.join(ROOT, ".env")
MARKER = os.path.join(ROOT, ".state_ok")

BUCKET = os.getenv("R2_BUCKET", "reelforge-state")
PREFIX = os.getenv("STATE_PREFIX", "prod").strip("/") + "/"
TERMINAL = ("PUBLISHED", "ERROR", "UPLOAD_FAILED", "FILE_MISSING", "ANALYSIS_FAILED")  # dosyası artık gerekmeyen statüler
BACKUPS_KEEP = 10


def die(msg):
    print(f"[state] HATA: {msg}", file=sys.stderr)
    sys.exit(1)


def _cf_get(path):
    req = urllib.request.Request("https://api.cloudflare.com/client/v4/" + path,
                                 headers={"Authorization": "Bearer " + os.environ["CLOUDFLARE_API_TOKEN"]})
    return json.load(urllib.request.urlopen(req, timeout=30))


def _s3_env():
    token = os.environ["CLOUDFLARE_API_TOKEN"]
    acc = os.environ["CLOUDFLARE_ACCOUNT_ID"]
    tid = None
    for path in ("user/tokens/verify", f"accounts/{acc}/tokens/verify"):
        try:
            tid = _cf_get(path)["result"]["id"]
            break
        except Exception:
            continue
    if not tid:
        die("Cloudflare API token doğrulanamadı.")
    env = dict(os.environ)
    env.update(AWS_ACCESS_KEY_ID=tid, AWS_SECRET_ACCESS_KEY=hashlib.sha256(token.encode()).hexdigest(), AWS_DEFAULT_REGION="auto")
    return env


_ENV = None


def aws(*args, check=True, capture=False):
    global _ENV
    if _ENV is None:
        _ENV = _s3_env()
    cmd = ["aws", "--endpoint-url", f"https://{os.environ['CLOUDFLARE_ACCOUNT_ID']}.r2.cloudflarestorage.com", "s3", *args]
    r = subprocess.run(cmd, env=_ENV, capture_output=capture, text=True)
    if check and r.returncode != 0:
        die(f"aws {' '.join(args[:2])} başarısız: {(r.stderr or '')[-300:]}")
    return r


def uri(key):
    return f"s3://{BUCKET}/{PREFIX}{key}"


def exists(key):
    return aws("ls", uri(key), check=False, capture=True).returncode == 0


def list_keys(sub):
    r = aws("ls", uri(sub), "--recursive", check=False, capture=True)
    keys = []
    for line in (r.stdout or "").splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4:
            keys.append(parts[3][len(PREFIX):])
    return keys


# --- .env ---------------------------------------------------------------------------

def set_env_var(name, value):
    lines = open(ENV_PATH, encoding="utf-8").read().splitlines() if os.path.exists(ENV_PATH) else []
    lines = [l for l in lines if not l.startswith(name + "=")] + [f"{name}={value}"]
    open(ENV_PATH, "w", encoding="utf-8").write("\n".join(lines) + "\n")


# --- varlıklar (yayınlanmamış videoların dosyaları) ----------------------------------

def root_id(media_id):
    return re.sub(r"(_\d+)?_sh\d+(_c)?$", "", re.sub(r"_c$", "", media_id))


def pending_assets():
    """{kök_id: [dosya yolları]} — terminal olmayan kayıtların data/files ve data/temp dosyaları."""
    conn = sqlite3.connect(DB_PATH)
    ids = [r[0] for r in conn.execute(
        f"SELECT media_id FROM media_items WHERE post_status NOT IN ({','.join('?' * len(TERMINAL))})", TERMINAL)]
    conn.close()
    groups = {}
    for d in (FILES_DIR, TEMP_DIR):
        if not os.path.isdir(d):
            continue
        names = os.listdir(d)
        for mid in ids:
            for n in names:
                if n.startswith(mid) and (len(n) == len(mid) or not n[len(mid)].isalnum()):
                    groups.setdefault(root_id(mid), set()).add(os.path.join(d, n))
    return {k: sorted(v) for k, v in groups.items()}


def push_assets():
    groups = pending_assets()
    want = set()
    for rid, files in groups.items():
        key = f"assets/{rid}.tgz"
        want.add(key)
        with tempfile.TemporaryDirectory() as td:
            tgz = os.path.join(td, "a.tgz")
            with tarfile.open(tgz, "w:gz") as t:
                for f in files:
                    t.add(f, arcname=os.path.relpath(f, ROOT))
            aws("cp", tgz, uri(key), "--only-show-errors")
        print(f"[state] asset yüklendi: {key} ({len(files)} dosya)")
    for key in list_keys("assets/"):
        if key not in want:
            aws("rm", uri(key), "--only-show-errors")
            print(f"[state] asset silindi (artık gerekmiyor): {key}")


def pull_assets():
    for key in list_keys("assets/"):
        if not key.endswith(".tgz"):
            continue
        with tempfile.TemporaryDirectory() as td:
            tgz = os.path.join(td, "a.tgz")
            aws("cp", uri(key), tgz, "--only-show-errors")
            with tarfile.open(tgz) as t:
                members = [m for m in t.getmembers() if m.isfile() and m.name.startswith(("data/files/", "data/temp/")) and ".." not in m.name]
                t.extractall(ROOT, members=members)
        print(f"[state] asset indirildi: {key}")


# --- komutlar -----------------------------------------------------------------------

def cmd_pull(init_empty):
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    if exists("media_schedule.db"):
        aws("cp", uri("media_schedule.db"), DB_PATH, "--only-show-errors")
        print("[state] DB indirildi.")
    elif init_empty:
        print("[state] R2'de DB yok, boş DB ile başlanıyor (--init-empty).")
    else:
        die(f"R2'de {PREFIX}media_schedule.db yok. Önce tohumla veya --init-empty ver.")
    if exists("ig_token.txt"):
        r = aws("cp", uri("ig_token.txt"), "-", check=True, capture=True)
        tok = r.stdout.strip()
        if tok:
            print(f"::add-mask::{tok}")
            set_env_var("ACCESS_TOKEN", tok)
            print("[state] Instagram token R2'den okundu.")
    pull_assets()
    open(MARKER, "w").write("ok")


def cmd_push():
    if not os.path.exists(MARKER):
        die("pull başarılı olmadı (.state_ok yok); R2 üzerine yazılmıyor.")
    if not os.path.exists(DB_PATH):
        die("DB yok, yazılacak bir şey yok.")
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    push_assets()                                    # önce dosyalar, DB en son
    aws("cp", DB_PATH, uri("media_schedule.db"), "--only-show-errors")
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    aws("cp", DB_PATH, uri(f"backups/media_schedule-{stamp}.db"), "--only-show-errors")
    for key in sorted(list_keys("backups/"))[:-BACKUPS_KEEP]:
        aws("rm", uri(key), "--only-show-errors")
    print("[state] DB ve varlıklar R2'ye yazıldı.")


def cmd_refresh_ig():
    tok = None
    if exists("ig_token.txt"):
        tok = aws("cp", uri("ig_token.txt"), "-", capture=True).stdout.strip()
    tok = tok or os.getenv("ACCESS_TOKEN", "").strip()
    if not tok:
        die("Yenilenecek Instagram token yok (ne R2'de ne ACCESS_TOKEN env'inde).")
    print(f"::add-mask::{tok}")
    url = "https://graph.instagram.com/refresh_access_token?" + urllib.parse.urlencode({"grant_type": "ig_refresh_token", "access_token": tok})
    try:
        body = json.load(urllib.request.urlopen(url, timeout=30))
    except Exception as e:
        die(f"Instagram yenileme başarısız ({type(e).__name__})")  # e URL (token) içerebilir, basılmaz
    new = body.get("access_token", "")
    if len(new) < 100:
        die("Instagram yenileme yanıtı geçersiz.")
    print(f"::add-mask::{new}")
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
        f.write(new)
    try:
        aws("cp", f.name, uri("ig_token.txt"), "--only-show-errors")
    finally:
        os.remove(f.name)
    print(f"[state] Instagram token yenilendi, R2'ye yazıldı. expires_in={body.get('expires_in')}")


def cmd_seed():
    import base64
    import gzip
    blob = os.environ.get("SEED_DB_GZ_B64", "")
    if not blob:
        die("SEED_DB_GZ_B64 boş.")
    if exists("media_schedule.db"):
        die(f"R2'de {PREFIX}media_schedule.db zaten var; üzerine yazılmıyor.")
    data = gzip.decompress(base64.b64decode(blob))
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    open(DB_PATH, "wb").write(data)
    conn = sqlite3.connect(DB_PATH)
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "DB bozuk"
    print("[state] tohum DB durumları:", conn.execute("SELECT post_status, COUNT(*) FROM media_items GROUP BY 1").fetchall())
    conn.close()
    aws("cp", DB_PATH, uri("media_schedule.db"), "--only-show-errors")
    back = os.path.join(tempfile.mkdtemp(), "back.db")
    aws("cp", uri("media_schedule.db"), back, "--only-show-errors")
    if hashlib.sha256(open(back, "rb").read()).hexdigest() != hashlib.sha256(data).hexdigest():
        die("R2'ye yazılan DB özeti eşleşmiyor.")
    print("[state] tohum DB R2'ye yazıldı ve doğrulandı (sha256 eşleşiyor).")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "pull":
        cmd_pull("--init-empty" in sys.argv)
    elif cmd == "push":
        cmd_push()
    elif cmd == "refresh-ig":
        cmd_refresh_ig()
    elif cmd == "seed":
        cmd_seed()
    else:
        print(__doc__)
        sys.exit(2)
