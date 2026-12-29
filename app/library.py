"""Turns a Telegram video message into a library entry (title + media row)."""
from __future__ import annotations

import json
import re
import threading
import logging
import time

from . import branding as brand
from .db import Database
from .parser import normalize, parse_media, words

log = logging.getLogger(__name__)
MIN_UNKNOWN_DURATION_SIZE = 50 * 1024 * 1024  # files without duration: keep only if >= 50MB


def _stored(chat: dict) -> dict | None:
    try:
        return json.loads(chat.get("branding") or "null")
    except ValueError:
        return None


def chat_branding(chat: dict, db: Database | None = None) -> dict | None:
    """Signature removed from this channel's names: learned automatically + your phrases from Settings."""
    auto = _stored(chat)
    phrases = db.strip_phrases() if db is not None else []
    if not auto and not phrases:
        return None
    return brand.combine(auto, phrases)


# "Boruto 154.mp4": a name and a bare number. Usually a sequel movie ("אבא גנוב 2"), but when one group has many
# of the same name with different numbers, they are the episodes of a series (an anime numbered 1..856).
NUM_TAIL = re.compile(r"^(.*\S)\s+(\d{1,4})$")
MIN_NUMBERED = 12  # this many different numbers of one name in a group = episodes, not movies
HIGH_NUMBER = 30   # ...or any number this high (no movie has a part 30)


def _num_tail(name: str) -> tuple[str, int] | None:
    m = NUM_TAIL.match((name or "").strip())
    if not m:
        return None
    n = int(m.group(2))
    return None if 1900 <= n <= 2100 else (m.group(1), n)  # a year is not an episode


def _norm_tail(norm: str) -> tuple[str, int] | None:
    """The same for a name key, which has no spaces: "boruto154" -> ("boruto", 154)."""
    m = re.match(r"^(.*\D)(\d{1,4})$", norm or "")
    if not m or len(m.group(1)) < 2:
        return None
    n = int(m.group(2))
    return None if 1900 <= n <= 2100 else (m.group(1), n)


def chat_series_norms(db: Database, chat_id: int) -> set[str]:
    """The series names already in this group (so "Boruto 155" joins "Boruto")."""
    return {(r["norm_name"] or "").split("@")[0] for r in db.q(
        "SELECT DISTINCT t.norm_name FROM media m JOIN titles t ON t.id = m.title_id "
        "WHERE m.chat_id = ? AND t.kind = 'series'", (chat_id,))}


def as_numbered_episode(info, series: set[str]) -> bool:
    """A "name + number" movie whose name is a series of this group: make it that series' episode."""
    if info.kind != "movie" or info.episode is not None or info.year:
        return False
    tail = _num_tail(info.name)
    if not tail or (normalize(tail[0]) or tail[0]) not in series:
        return False
    info.kind, info.name, info.episode = "series", tail[0], tail[1]
    info.season = info.season or 1
    return True


def join_numbered_episodes(db: Database, chat_id: int) -> int:
    """Files of one group named "Boruto 1" ... "Boruto 154" that were filed as many movies: one series."""
    rows = db.q("SELECT m.id, m.auto_norm, m.file_name, m.caption, m.season FROM media m "
                "JOIN titles t ON t.id = m.title_id WHERE m.chat_id = ? AND t.kind = 'movie' AND m.manual = 0 "
                "AND m.auto_norm IS NOT NULL", (chat_id,))
    chat = db.get_chat(chat_id) or {}
    branding = chat_branding(chat, db) if chat else None
    groups: dict[str, list] = {}
    for r in rows:
        tail = _norm_tail(r["auto_norm"])
        if not tail:
            continue
        if parse_media(r["caption"], r["file_name"], fallback_name=chat.get("title", ""), branding=branding).year:
            continue  # "סרט 12 (2001)": a dated movie, not an episode
        groups.setdefault(tail[0], []).append((r, tail[1]))
    moved = 0
    for base, items in groups.items():
        numbers = {n for _, n in items}
        if len(numbers) < MIN_NUMBERED and max(numbers) < HIGH_NUMBER:
            continue  # a few numbered parts: sequel movies
        first = items[0][0]
        info = parse_media(first["caption"], first["file_name"], fallback_name=chat.get("title", ""), branding=branding)
        tail = _num_tail(info.name)
        name = tail[0] if tail else base
        title_id = db.get_or_create_title("series", name, base, None, soft=True,
                                          origin=media_origin(first["caption"], first["file_name"], chat))
        with db._lock:
            db.conn.executemany("UPDATE media SET title_id = ?, episode = ?, season = COALESCE(season, 1), "
                                "auto_norm = ? WHERE id = ?", [(title_id, n, base, r["id"]) for r, n in items])
            db.conn.commit()
        db.version += 1
        moved += len(items)
        log.info("chat %s: %d numbered files joined into the series %s", chat_id, len(items), base)
    if moved:
        db.delete_empty_titles()
    return moved


def add_video(db: Database, v, chat: dict | str, min_duration: int = 0) -> bool:
    """Returns True when a new media row was created."""
    if min_duration:
        if v.duration:
            if v.duration < min_duration:
                return False
        elif v.size < MIN_UNKNOWN_DURATION_SIZE:
            return False
    if isinstance(chat, str):
        chat = {"title": chat}
    if db.has_media(v.chat_id, v.msg_id):  # already in the library (e.g. a full re-scan): nothing to do
        return False
    if "_branding" not in chat:  # the same for every video of this group: work it out once per scan
        chat["_branding"] = chat_branding(chat, db)
    info = parse_media(v.caption, v.file_name, fallback_name=chat.get("title", ""), branding=chat["_branding"])
    if "_series" not in chat and chat.get("id") is not None:  # once per group per scan
        chat["_series"] = chat_series_norms(db, chat["id"])
    as_numbered_episode(info, chat.get("_series") or set())
    if info.kind == "series" and not info.season_explicit and chat.get("default_season"):
        info.season = chat["default_season"]
    norm = normalize(info.name) or info.name
    # when the site got it: now - except on a group's very first scan, where its old posts are not "new"
    first_scan = "last_msg_id" in chat and not chat["last_msg_id"]
    found_at = v.date if first_scan and v.date else time.time()
    title_id = db.get_or_create_title(info.kind, info.name, norm, info.year, soft=True,
                                      origin=media_origin(v.caption, v.file_name, chat))
    new_id = db.add_media(
        _soft=True,
        auto_norm=norm,
        chat_id=v.chat_id,
        msg_id=v.msg_id,
        title_id=title_id,
        season=info.season,
        episode=info.episode,
        file_name=v.file_name,
        caption=v.caption,
        size=v.size,
        mime=v.mime,
        duration=v.duration,
        width=v.width,
        height=v.height,
        added_at=v.date,
        found_at=found_at,
    )
    if new_id is None:
        db.delete_empty_titles()
    elif info.kind == "series":  # a new episode: ask TMDB again when it aired (for the "פרק חדש" badge)
        db.x("UPDATE titles SET tmdb_details = 0 WHERE id = ? AND tmdb_id IS NOT NULL AND tmdb_details = 1",
             (title_id,), soft=True)
    return new_id is not None


# Where a show comes from, when the group does not say: hints in the Telegram text
_IL_HINTS = re.compile(r"רשת\s*13|רשת\b|קשת\s*12|קשת\b|כאן\s*11|ערוץ\s*(?:1|2|10|12|13|14|24)\b|\bhot\b|\byes\b|"
                       r"שודר\s*ב|ישראלית?\b|ישראליות\b", re.I)
_INTL_HINTS = re.compile(r"מתורגמ|תרגום|תורגם|כתוביות|\bsubs?\b|hebsub", re.I)


def media_origin(caption: str | None, file_name: str | None, chat: dict | None) -> str | None:
    """'il' (Israeli), 'intl' (from abroad) or None (unknown). The group's own setting wins."""
    if chat and chat.get("origin") in ("il", "intl"):
        return chat["origin"]
    text = f"{caption or ''} {file_name or ''}"
    il, intl = bool(_IL_HINTS.search(text)), bool(_INTL_HINTS.search(text))
    return "il" if il and not intl else "intl" if intl and not il else None


def _corpus(db: Database) -> list:
    return [(r["caption"], r["duration"]) for r in db.q("SELECT caption, duration FROM media")]


def regroup_chat(db: Database, chat_id: int, corpus: list | None = None, force: bool = False) -> int:
    """Learn the channel's signature from all its captions and re-file its videos under clean names.

    Only videos that still sit where the automatic parser put them are moved, so manual
    fixes, merges (yours or TMDB's) are kept. Returns how many videos moved.
    """
    chat = db.get_chat(chat_id)
    if not chat:
        return 0
    rows = db.q("SELECT m.id, m.title_id, m.caption, m.file_name, m.manual, m.duration, m.auto_norm, "
                "t.kind, t.norm_name, t.tmdb_id, t.origin FROM media m "
                "JOIN titles t ON t.id = m.title_id WHERE m.chat_id = ?", (chat_id,))
    old = _stored(chat)  # what was used last time (auto + phrases)
    if corpus is None:
        corpus = _corpus(db)
    new = brand.combine(brand.detect([(r["caption"], r["duration"]) for r in rows], corpus), db.strip_phrases())
    db.x("UPDATE chats SET branding = ? WHERE id = ?", (json.dumps(new, ensure_ascii=False), chat_id))
    if new == old and not force:
        return 0
    started = time.time()
    series = chat_series_norms(db, chat_id)
    # 1. work out the moves (slow part, no lock held so the site stays responsive)
    moves = []
    for r in rows:
        if r["manual"]:
            continue
        fallback = chat["title"]
        if r["auto_norm"] is not None and r["auto_norm"] != r["norm_name"] and r["tmdb_id"] is not None:
            continue  # TMDB merged it into an entry with another name: leave it there
        info = parse_media(r["caption"], r["file_name"], fallback, new)
        as_numbered_episode(info, series)
        norm = normalize(info.name) or info.name
        origin = media_origin(r["caption"], r["file_name"], chat)
        base = (r["norm_name"] or "").split("@")[0]
        if info.kind != r["kind"] or norm != base or (origin and r["origin"] and origin != r["origin"]):
            # a season found in the name ("הישרדות 8 פרק 3") moves along with it
            season = info.season if info.kind == "series" and info.season_explicit else None
            numbered = info.episode if info.kind == "series" and r["kind"] == "movie" else None
            moves.append((r["id"], r["title_id"], info.kind, norm, info.name, info.year, season, origin, numbered))
    if not moves:
        return 0
    # 2. apply them in one transaction
    cache: dict[tuple[str, str], int] = {}
    with db._lock:
        conn = db.conn
        for media_id, _current, kind, norm, name, year, season, origin, numbered in moves:
            key = (kind, norm, year, origin)
            if key not in cache:
                tid, new_key = db.resolve_title(conn, kind, norm, year, origin)
                cache[key] = tid or conn.execute(
                    "INSERT INTO titles (kind, name, norm_name, name_key, year, created_at, origin) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (kind, name, new_key, normalize(name), year, time.time(), origin)).lastrowid
            conn.execute("UPDATE media SET title_id = ?, auto_norm = ?, season = COALESCE(?, season), "
                         "episode = COALESCE(?, episode) WHERE id = ?",
                         (cache[key], norm, season, numbered, media_id))
        conn.execute("DELETE FROM titles WHERE NOT EXISTS (SELECT 1 FROM media m WHERE m.title_id = titles.id)")
        conn.commit()
        db.version += 1
    log.info("chat %s: %d videos re-filed under clean names (%.1fs)", chat_id, len(moves), time.time() - started)
    return len(moves)


# ------------------------------------------------------------ same title, extra words
def _title_rows(db: Database) -> list[dict]:
    # its own connection: the site does not wait for this big read
    rows = db._reader_q("""SELECT t.id, t.kind, t.name, t.year, t.tmdb_id, t.poster,
                          MAX(m.duration) AS duration, MAX(m.manual) AS manual, COUNT(m.id) AS files
                   FROM titles t JOIN media m ON m.title_id = t.id AND m.hidden = 0 GROUP BY t.id""")
    for r in rows:
        r["_w"] = tuple(words(r["name"] or "").split())
    return rows


def _num(word: str) -> bool:
    return any(ch.isdigit() for ch in word)


def _years_ok(a: dict, b: dict) -> bool:
    return not (a["year"] and b["year"] and abs(a["year"] - b["year"]) > 1)


def _contained_pairs(rows: list[dict]) -> list[dict]:
    """A title whose name CONTAINS another title's whole name, with extra words before and/or after:
    "חן סרטים אבא גנוב 2 ישראלי הועלה" contains "אבא גנוב 2". Rules that keep different titles apart:
    the inner name has at least two words; no number right before or after it ("אבא גנוב" is not inside
    "אבא גנוב 2"), except "1" right after a name without a number ("אבא גנוב 1" = TMDB's "אבא גנוב")."""
    index: dict[tuple, list[dict]] = {}
    for r in rows:
        w = r["_w"]
        if len(w) >= 2:
            index.setdefault((r["kind"], w), []).append(r)
            if not _num(w[-1]):  # the first movie of a series is often named without "1"
                index.setdefault((r["kind"], w + ("1",)), []).append(r)
    pairs, seen = [], set()
    for host in rows:
        w = host["_w"]
        n = len(w)
        if n < 3:
            continue
        rank = 0
        for size in range(n, 1, -1):  # longer inner names first (all of it: "אבא גנוב 1" = "אבא גנוב")
            for i in range(0, n - size + 1):
                inner = w[i:i + size]
                before, after = w[:i], w[i + size:]
                if (before and _num(before[-1])) or (after and _num(after[0])):
                    continue
                for t in index.get((host["kind"], inner), []):
                    if t["id"] == host["id"] or len(t["_w"]) >= n or not _years_ok(t, host):
                        continue
                    if (t["id"], host["id"]) in seen:
                        continue
                    seen.add((t["id"], host["id"]))
                    pairs.append({"short": t, "long": host, "rank": rank,
                                  "extras": [x for x in (" ".join(before), " ".join(after)) if x]})
                    rank += 1
    return pairs  # every candidate of a host, best (longest inner name) first


def _similar_pairs(db: Database, rows: list[dict] | None = None) -> list[dict]:
    """Titles whose name is another title's name plus one or two extra words at the start or the end
    ("אבא גנוב 1" / "אבא גנוב 1 גוזלן"). Extra words with digits never count ("אבא גנוב" / "אבא גנוב 2")."""
    rows = rows if rows is not None else _title_rows(db)
    index: dict[tuple, list[dict]] = {}
    for r in rows:
        if r["_w"]:
            index.setdefault((r["kind"], r["_w"]), []).append(r)
    pairs, seen = [], set()
    for r in rows:
        w = r["_w"]
        if len(w) < 2:
            continue
        for cut in (-1, -2, 1, 2):
            short, extra = (w[:cut], w[cut:]) if cut < 0 else (w[cut:], w[:cut])
            if not short or len("".join(short)) < 2 or any(_num(x) for x in extra):
                continue
            for o in index.get((r["kind"], short), []):
                if o["id"] == r["id"] or (o["id"], r["id"]) in seen or not _years_ok(o, r):
                    continue
                if o["tmdb_id"] and r["tmdb_id"] and o["tmdb_id"] != r["tmdb_id"]:
                    continue
                seen.add((o["id"], r["id"]))
                pairs.append({"short": o, "long": r, "extra": " ".join(extra), "extras": [" ".join(extra)]})
    return pairs


def _same_length(a: dict, b: dict, ratio: float = 0.03, floor: float = 90) -> bool:
    da, db_ = a["duration"], b["duration"]
    return bool(da and db_ and abs(da - db_) <= max(ratio * max(da, db_), floor))


def split_mixed_titles(db: Database) -> int:
    """A title holding both Israeli and foreign videos of the same name (Israeli and American "הישרדות"):
    the videos of the other origin move to their own title. Uses each group's setting and hints in the text."""
    rows = db.q("""SELECT m.id, m.title_id, m.caption, m.file_name, c.origin AS chat_origin
                   FROM media m LEFT JOIN chats c ON c.id = m.chat_id WHERE m.manual = 0""")
    by_title: dict[int, dict[str, list[int]]] = {}
    for r in rows:
        o = media_origin(r["caption"], r["file_name"], {"origin": r["chat_origin"]})
        if o:
            by_title.setdefault(r["title_id"], {}).setdefault(o, []).append(r["id"])
    moved = 0
    for title_id, groups in by_title.items():
        if len(groups) < 2:
            continue
        t = db.get_title(title_id)
        if not t:
            continue
        keep = t.get("origin")
        if keep not in groups:  # which show the title is: TMDB's original name in Hebrew = Israeli, else the larger group
            keep = "il" if (t.get("original_name") and any("\u0590" <= ch <= "\u05ff" for ch in t["original_name"])) \
                else max(groups, key=lambda k: len(groups[k]))
        other = "intl" if keep == "il" else "il"
        base = (t["norm_name"] or "").split("@")[0]
        with db._lock:
            conn = db.conn
            conn.execute("UPDATE titles SET origin = ? WHERE id = ?", (keep, title_id))
            key = f"{base}@{other}"
            row = conn.execute("SELECT id FROM titles WHERE kind = ? AND norm_name = ?", (t["kind"], key)).fetchone()
            new_id = row[0] if row else conn.execute(
                "INSERT INTO titles (kind, name, norm_name, name_key, year, created_at, origin) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (t["kind"], t["name"], key, t.get("name_key") or base, None, time.time(), other)).lastrowid
            conn.executemany("UPDATE media SET title_id = ? WHERE id = ?", [(new_id, i) for i in groups[other]])
            conn.commit()
            db.version += 1
        moved += len(groups[other])
        log.info("%s: %d videos of the %s show moved to their own title", t["name"], len(groups[other]),
                 "Israeli" if other == "il" else "foreign")
    return moved


def merge_similar_movies(db: Database) -> int:
    """Join uploads of the same movie that carry extra words in the name (all uploads stay inside as
    versions). 1) one extra word at the start or end; 2) the name of a movie already in the library inside
    a longer name ("חן סרטים אבא גנוב 2 ישראלי הועלה"). Always only with a file of the same length.
    Series are only suggested (episodes of different series have similar lengths)."""
    merged = 0
    rows = _title_rows(db)
    for p in _similar_pairs(db, rows):
        a, b = p["short"], p["long"]
        if a["kind"] != "movie" or a["manual"] or b["manual"] or not _same_length(a, b):
            continue
        # Only ONE extra word, and TMDB must not know the longer name as a movie of its own
        # ("הנוקמים" / "הנוקמים עידן אולטרון" are two movies of almost the same length).
        if len(p["extra"].split()) != 1 or (b["tmdb_id"] and b["tmdb_id"] != a["tmdb_id"]):
            continue
        if not db.get_title(a["id"]) or not db.get_title(b["id"]):
            continue  # one of them was joined already in this round
        db.merge_titles(b["id"], a["id"])
        merged += 1
    rows = _title_rows(db)
    joined: set[int] = set()
    for p in _contained_pairs(rows):
        t, host = p["short"], p["long"]
        if host["id"] in joined or t["id"] in joined:
            continue
        if t["kind"] != "movie" or host["tmdb_id"] or host["manual"] or not _same_length(t, host, 0.02, 90):
            continue  # TMDB knows the longer name as its own movie, or the length differs: try the next one
        if not db.get_title(t["id"]) or not db.get_title(host["id"]):
            continue
        db.merge_titles(host["id"], t["id"])
        joined.add(host["id"])
        merged += 1
    if merged:
        log.info("%d movies with extra words in the name joined with the same movie", merged)
    return merged


DUPS_REFRESH_SECONDS = 300


def possible_duplicates(db: Database, wait: bool = True) -> list[dict] | None:
    """What is left for you to decide: looks like the same title but was not joined automatically.
    Working this out takes seconds on a phone, so after library changes the last answer is kept and a new one is
    worked out in the background at most every 5 minutes; after you dismiss one, it is worked out again at once.
    wait=False: never work it out here (None = not known yet)."""
    dismissed = db.get_pref("dup_dismissed")
    cached = getattr(db, "_dups_cache", None)  # (version, dismissed, when, list)
    if cached and cached[1] == dismissed and not (db.always_fresh and cached[0] != db.version):
        if cached[0] != db.version and time.time() - cached[2] > DUPS_REFRESH_SECONDS:
            _dups_in_background(db)
        return cached[3]
    if not wait:
        _dups_in_background(db)
        return cached[3] if cached else None
    with _dups_lock:
        cached = getattr(db, "_dups_cache", None)
        if not cached or cached[1] != dismissed or (db.always_fresh and cached[0] != db.version):
            version = db.version
            db._dups_cache = cached = (version, dismissed, time.time(), _possible_duplicates(db))
    return cached[3]


_dups_lock = threading.Lock()


def _dups_in_background(db: Database) -> None:
    if getattr(db, "_dups_running", False):
        return
    db._dups_running = True

    def run() -> None:
        try:
            with _dups_lock:
                dismissed, version = db.get_pref("dup_dismissed"), db.version
                db._dups_cache = (version, dismissed, time.time(), _possible_duplicates(db))
        except Exception:  # noqa: BLE001
            log.exception("working out possible duplicates failed")
        finally:
            db._dups_running = False
    threading.Thread(target=run, daemon=True).start()


def _possible_duplicates(db: Database) -> list[dict]:
    try:
        dismissed = set(json.loads(db.get_pref("dup_dismissed") or "[]"))
    except ValueError:
        dismissed = set()
    rows = _title_rows(db)
    out, keys = [], set()
    contained = sorted(_contained_pairs(rows), key=lambda p: (not p["short"]["tmdb_id"], p["rank"]))
    hosts: set[int] = set()
    for p in _similar_pairs(db, rows) + contained:
        a, b = p["short"], p["long"]
        key = f"{min(a['id'], b['id'])}-{max(a['id'], b['id'])}"
        if key in dismissed or key in keys or ("rank" in p and b["id"] in hosts):
            continue  # one suggestion per long name: the best match (a TMDB title, the longest name)
        keys.add(key)
        hosts.add(b["id"])
        out.append({"key": key, "kind": a["kind"], "extra": " … ".join(p["extras"]), "extras": p["extras"],
                    "a": {k: a[k] for k in ("id", "name", "year", "poster", "files", "duration")},
                    "b": {k: b[k] for k in ("id", "name", "year", "poster", "files", "duration")}})
    return out


def recheck_foreign_matches(db: Database) -> None:
    """Once: series with a Hebrew name that TMDB tied to a foreign show (its original name has no Hebrew) are
    looked up again, now that Israeli shows with the same name come first. Your own names/choices are kept."""
    if db.get_pref("tmdb_he_recheck") == "1":
        return
    rows = db.q("""SELECT id, name, original_name FROM titles WHERE kind = 'series' AND tmdb_id IS NOT NULL
                   AND name_manual = 0 AND original_name IS NOT NULL""")
    heb = lambda s: any("\u0590" <= ch <= "\u05ff" for ch in s or "")  # noqa: E731
    ids = [r["id"] for r in rows if heb(r["name"]) and not heb(r["original_name"])]
    with db._lock:
        db.conn.executemany("UPDATE titles SET tmdb_id = NULL, tmdb_checked = 0, tmdb_details = 0 WHERE id = ?",
                            [(i,) for i in ids])
        db.conn.commit()
    db.set_pref("tmdb_he_recheck", "1")
    log.info("%d series with a Hebrew name will be matched on TMDB again", len(ids))


def refresh_series_years(db: Database) -> None:
    """Once: series already matched on TMDB fetch their details again to learn their latest season's year."""
    if db.get_pref("series_last_year") == "1":
        return
    db.x("UPDATE titles SET tmdb_details = 0 WHERE kind = 'series' AND tmdb_id IS NOT NULL", soft=True)
    db.set_pref("series_last_year", "1")


def join_numbered_everywhere(db: Database) -> None:
    """Once: groups whose episodes were filed as many movies ("Boruto 1" ... "Boruto 154") become series."""
    if db.get_pref("numbered_eps") == "1":
        return
    n = sum(join_numbered_episodes(db, c["id"]) for c in db.chats())
    if n:
        log.info("%d numbered files joined into series", n)
    db.set_pref("numbered_eps", "1")


def refresh_made_in_israel(db: Database) -> None:
    """Once: everything matched on TMDB fetches its details again to learn where it was made ("ישראלי")."""
    if db.get_pref("made_in_il") == "1":
        return
    db.x("UPDATE titles SET tmdb_details = 0 WHERE tmdb_id IS NOT NULL AND made_in_il IS NULL", soft=True)
    db.set_pref("made_in_il", "1")


def refresh_release_dates(db: Database) -> None:
    """Once: everything matched on TMDB fetches its details again to learn when it came out to watch."""
    if db.get_pref("avail_dates") == "1":
        return
    db.x("UPDATE titles SET tmdb_details = 0 WHERE tmdb_id IS NOT NULL AND avail_at IS NULL", soft=True)
    db.set_pref("avail_dates", "1")


def refresh_movie_collections(db: Database) -> None:
    """Once: movies already matched on TMDB fetch their details again to learn which movie series they belong to."""
    if db.get_pref("movie_collections") == "1":
        return
    db.x("UPDATE titles SET tmdb_details = 0 WHERE kind = 'movie' AND tmdb_id IS NOT NULL AND collection_id IS NULL",
         soft=True)
    db.set_pref("movie_collections", "1")


def retry_unmatched(db: Database) -> None:
    """Once after the smarter TMDB search arrived: look again for titles TMDB did not find before."""
    if db.get_pref("tmdb_retry") == "smart1":
        return
    db.x("UPDATE titles SET tmdb_checked = 0 WHERE tmdb_id IS NULL", soft=True)
    db.set_pref("tmdb_retry", "smart1")


def regroup_all(db: Database, force: bool = False, only: set | None = None) -> int:
    """Re-learn every channel's signature (the whole library is used to confirm them).
    force: also re-file when only the name parser itself changed (after an update).
    only: just these groups (the ones a scan found new videos in)."""
    corpus = _corpus(db)
    moved = sum(regroup_chat(db, c["id"], corpus, force) for c in db.chats() if only is None or c["id"] in only)
    moved += sum(join_numbered_episodes(db, c["id"]) for c in db.chats() if only is None or c["id"] in only)
    moved += db.merge_by_name()
    moved += split_mixed_titles(db)
    moved += merge_similar_movies(db)
    db.x("UPDATE media SET auto_norm = (SELECT norm_name FROM titles t WHERE t.id = media.title_id) "
         "WHERE auto_norm IS NULL AND manual = 0")
    repair(db)
    return moved


def repair(db: Database) -> int:
    """Give videos that lost their title (e.g. an interrupted update) a title again."""
    fixed = 0
    for m in db.orphan_media():
        chat = db.get_chat(m["chat_id"]) or {"title": ""}
        info = parse_media(m["caption"], m["file_name"], chat.get("title", ""), chat_branding(chat, db))
        norm = normalize(info.name) or info.name
        title_id = db.get_or_create_title(info.kind, info.name, norm, info.year)
        db.update_media(m["id"], title_id=title_id)
        fixed += 1
    if fixed:
        log.warning("repaired %d videos without a title", fixed)
    return fixed


NORM_VERSION = "2"  # bump when parser.normalize() changes


def migrate_norms(db: Database) -> int:
    """Re-key existing titles after normalize() changed; titles that now share a key are merged
    (the one with TMDB info is kept), so posters, progress and edits are not lost."""
    if db.get_pref("norm_version") == NORM_VERSION:
        return 0
    started, merged = time.time(), 0
    with db._lock:
        conn = db.conn
        groups: dict[tuple[str, str], list] = {}
        for tid, kind, norm, tmdb in conn.execute("SELECT id, kind, norm_name, tmdb_id FROM titles"):
            groups.setdefault((kind, normalize(norm) or norm), []).append((tid, norm, tmdb))
        for (kind, key), rows in groups.items():
            rows.sort(key=lambda r: (r[2] is None, r[0]))  # keep a title that has TMDB info, else the oldest
            dst = rows[0][0]
            for tid, _, _ in rows[1:]:
                conn.execute("UPDATE media SET title_id = ? WHERE title_id = ?", (dst, tid))
                conn.execute("DELETE FROM titles WHERE id = ?", (tid,))
                merged += 1
            if rows[0][1] != key:
                conn.execute("UPDATE titles SET norm_name = ? WHERE id = ?", (key, dst))
        keys: dict[str, str] = {}
        changes = []
        for mid, old in conn.execute("SELECT id, auto_norm FROM media WHERE auto_norm IS NOT NULL").fetchall():
            new = keys.get(old) or keys.setdefault(old, normalize(old) or old)
            if new != old:
                changes.append((new, mid))
        conn.executemany("UPDATE media SET auto_norm = ? WHERE id = ?", changes)  # by id: no full scans
        conn.commit()
        db.version += 1
    db.set_pref("norm_version", NORM_VERSION)
    log.info("name keys updated: %d duplicate titles merged (%.1fs)", merged, time.time() - started)
    return merged
