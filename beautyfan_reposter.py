import os
import json
import time
import random
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse

from atproto import Client, models


# ============================================================
# BEAUTYFAN TOTAL REPOSTER
#
# RUN_1:
#   Repost Always + Multibooster
#   + Promo Random + Own Posts
#
# RUN_2:
#   Repost Always + Promo Last
#   + Own Posts
#
# Hashtags:
#   UITGESCHAKELD - HASHTAGS is leeg.
#
# Likes:
#   Alleen na succesvolle normale repost.
#   Nooit unliken.
#
# Repost Always reboost: UIT
# ============================================================


# ------------------------------------------------------------
# ACCOUNT / ENVIRONMENT
# ------------------------------------------------------------

USERNAME = os.getenv("BSKY_USERNAME", "beautyfan.bsky.social")
PASSWORD = os.getenv("BSKY_PASSWORD")

RUN_MODE = os.getenv("RUN_MODE", "RUN_1").upper()
STATE_FILE = os.getenv("STATE_FILE", "state_beautyfan.json")


# ------------------------------------------------------------
# SETTINGS
# ------------------------------------------------------------

MAX_ACTIONS = 100
MAX_PER_USER = 5

NORMAL_LOOKBACK_HOURS = 10
PROMO_MAX_AGE_HOURS = 12

PROMO_RANDOM_POOL = 25
PROMO_RANDOM_REUSE_HOURS = 24

SLEEP_SECONDS = 2


# ------------------------------------------------------------
# BLUESKY LISTS
# ------------------------------------------------------------

REPOST_ALWAYS_LIST = (
    "https://bsky.app/profile/did:plc:cvfulblhg2fttolrunih4ldv/"
    "lists/3n5scryylgd23"
)

MULTIBOOSTER_LIST = (
    "https://bsky.app/profile/did:plc:cvfulblhg2fttolrunih4ldv/"
    "lists/3mwtff5vfya23"
)

PROMO_LAST_LIST = (
    "https://bsky.app/profile/did:plc:cvfulblhg2fttolrunih4ldv/"
    "lists/3mwtffqd34u2l"
)

PROMO_RANDOM_LIST = (
    "https://bsky.app/profile/did:plc:cvfulblhg2fttolrunih4ldv/"
    "lists/3mwtfgf5egc22"
)

HASHTAG_BLACKLIST_LIST = (
    "https://bsky.app/profile/did:plc:cvfulblhg2fttolrunih4ldv/"
    "lists/3mfr6dhkalx2h"
)

# Leeg = hashtag zoeken uitgeschakeld.
HASHTAGS = []


# ------------------------------------------------------------
# GLOBALS / CACHE
# ------------------------------------------------------------

client = Client()
state = {}
actions = 0

_list_cache = {}
_author_cache = {}
_blacklist_cache = None


# ------------------------------------------------------------
# TIME / STATE
# ------------------------------------------------------------

def now_utc():
    return datetime.now(timezone.utc)


def parse_dt(value):
    if not value:
        return None

    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))

        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)

        return dt.astimezone(timezone.utc)

    except Exception:
        return None


def post_datetime(post):
    record = getattr(post, "record", None)
    created = getattr(record, "created_at", None)

    if not created:
        created = getattr(post, "indexed_at", None)

    return parse_dt(created)


def age_ok(post, hours):
    dt = post_datetime(post)

    if not dt:
        return False

    return now_utc() - dt <= timedelta(hours=hours)


def load_state():
    default = {
        "normal_reposts": {},
        "likes": {},
        "promo_random_used": {},
        "multibooster_seen": {},
    }

    if not os.path.exists(STATE_FILE):
        return default

    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)

        for key, value in default.items():
            data.setdefault(key, value)

        return data

    except Exception as e:
        print(f"STATE WARNING: {e}")
        return default


def save_state():
    temp = STATE_FILE + ".tmp"

    with open(temp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)

    os.replace(temp, STATE_FILE)


# ------------------------------------------------------------
# URL HELPERS
# ------------------------------------------------------------

def extract_list_uri(url):
    parsed = urlparse(url)
    parts = parsed.path.strip("/").split("/")

    if len(parts) < 4:
        raise ValueError(f"Ongeldige lijst-URL: {url}")

    profile = parts[1]
    list_rkey = parts[3]

    if profile.startswith("did:"):
        did = profile
    else:
        did = client.resolve_handle(profile).did

    return f"at://{did}/app.bsky.graph.list/{list_rkey}"


# ------------------------------------------------------------
# LIST MEMBERS
# Cached: each list is fetched only once per run.
# ------------------------------------------------------------

def members_from_list(url, label):
    if not url:
        return []

    if url in _list_cache:
        return _list_cache[url]

    members = []
    cursor = None

    try:
        list_uri = extract_list_uri(url)

        while True:
            params = {
                "list": list_uri,
                "limit": 100,
            }

            if cursor:
                params["cursor"] = cursor

            result = client.app.bsky.graph.get_list(params=params)

            for item in result.items:
                did = item.subject.did

                if did not in members:
                    members.append(did)

            cursor = getattr(result, "cursor", None)

            if not cursor:
                break

        print(f"[{label}] {len(members)} lijstleden geladen")

    except Exception as e:
        print(f"[{label}] LIST ERROR: {e}")

    _list_cache[url] = members
    return members


# ------------------------------------------------------------
# AUTHOR FEED
# Cached per author and requested limit.
# ------------------------------------------------------------

def author_feed(actor, limit=20, label="FEED"):
    key = (actor, limit)

    if key in _author_cache:
        return _author_cache[key]

    try:
        result = client.get_author_feed(
            actor=actor,
            limit=limit
        )

        posts = []

        for item in result.feed:
            if getattr(item, "reason", None) is not None:
                continue

            posts.append(item.post)

        _author_cache[key] = posts
        return posts

    except Exception as e:
        print(f"[{label}] FEED ERROR {actor}: {e}")
        _author_cache[key] = []
        return []


# ------------------------------------------------------------
# MEDIA FILTER
# Only direct image/video posts.
# No replies, quotes or external links.
# ------------------------------------------------------------

def suitable(post):
    record = getattr(post, "record", None)

    if not record:
        return False

    if getattr(record, "reply", None) is not None:
        return False

    embed = getattr(record, "embed", None)

    if isinstance(
        embed,
        (
            models.AppBskyEmbedRecord.Main,
            models.AppBskyEmbedRecordWithMedia.Main,
        ),
    ):
        return False

    return isinstance(
        embed,
        (
            models.AppBskyEmbedImages.Main,
            models.AppBskyEmbedVideo.Main,
        ),
    )


# ------------------------------------------------------------
# BLACKLIST
# ------------------------------------------------------------

def get_blacklist():
    global _blacklist_cache

    if _blacklist_cache is not None:
        return _blacklist_cache

    _blacklist_cache = set(
        members_from_list(
            HASHTAG_BLACKLIST_LIST,
            "HASHTAG BLACKLIST"
        )
    )

    print(f"[BLACKLIST] {len(_blacklist_cache)} accounts")
    return _blacklist_cache


# ------------------------------------------------------------
# LIKE AFTER SUCCESSFUL NORMAL REPOST
# ------------------------------------------------------------

def like_after_action(post):
    if post.uri in state["likes"]:
        return

    try:
        client.like(post.uri, post.cid)

        state["likes"][post.uri] = now_utc().isoformat()

        print(f"[LIKE] {post.uri}")

        time.sleep(SLEEP_SECONDS)

    except Exception as e:
        print(f"LIKE ERROR: {e}")


# ------------------------------------------------------------
# NORMAL REPOST
# ------------------------------------------------------------

def repost(post, label, do_like=True):
    global actions

    if actions >= MAX_ACTIONS:
        return False

    if post.uri in state["normal_reposts"]:
        return False

    try:
        client.repost(post.uri, post.cid)

        state["normal_reposts"][post.uri] = now_utc().isoformat()
        actions += 1

        print(f"[REPOST] {label}: {post.uri}")

        if do_like:
            like_after_action(post)

        time.sleep(SLEEP_SECONDS)
        return True

    except Exception as e:
        msg = str(e).lower()

        if "already" in msg or "duplicate" in msg:
            state["normal_reposts"][post.uri] = now_utc().isoformat()

        print(f"REPOST ERROR [{label}]: {e}")
        return False


# ------------------------------------------------------------
# REBOOST
# Fetches fresh viewer data.
# Removes existing repost with delete_repost(uri).
# Then reposts.
# ------------------------------------------------------------

def reboost(post, label, do_like=False):
    global actions

    if actions >= MAX_ACTIONS:
        return False

    try:
        # Fetch fresh post data to check existing repost.
        try:
            result = client.app.bsky.feed.get_posts(
                {"uris": [post.uri]}
            )

            if result.posts:
                viewer = getattr(result.posts[0], "viewer", None)
                existing_repost = (
                    getattr(viewer, "repost", None)
                    if viewer else None
                )

                if existing_repost:
                    client.delete_repost(post.uri)

                    print(f"[UNREPOST] {label}: {post.uri}")
                    time.sleep(SLEEP_SECONDS)

        except Exception as e:
            print(f"UNREPOST NOTE [{label}]: {e}")

        # Publish repost again.
        client.repost(post.uri, post.cid)

        actions += 1

        print(f"[REBOOST] {label}: {post.uri}")

        if do_like:
            like_after_action(post)

        time.sleep(SLEEP_SECONDS)
        return True

    except Exception as e:
        print(f"REBOOST ERROR [{label}]: {e}")
        return False


# ------------------------------------------------------------
# REPOST ALWAYS
# ------------------------------------------------------------

def collect_repost_always():
    print("[REPOST ALWAYS] ophalen...")

    candidates = []

    for actor in members_from_list(
        REPOST_ALWAYS_LIST,
        "REPOST ALWAYS"
    ):

        for post in author_feed(actor, 50, "REPOST ALWAYS"):

            if not suitable(post):
                continue

            if not age_ok(post, NORMAL_LOOKBACK_HOURS):
                continue

            candidates.append((post, "Repost Always"))

    print(f"[REPOST ALWAYS] {len(candidates)} geschikte posts")
    return candidates


# ------------------------------------------------------------
# HASHTAGS
# Empty HASHTAGS means no hashtag searches.
# ------------------------------------------------------------

def collect_hashtags():
    active = [
        hashtag.strip()
        for hashtag in HASHTAGS
        if hashtag and hashtag.strip()
    ]

    if not active:
        print("[HASHTAGS] uitgeschakeld: geen actieve hashtags")
        return []

    print("[HASHTAGS] zoeken...")

    blacklist = get_blacklist()
    candidates = []

    for hashtag in active:

        try:
            result = client.app.bsky.feed.search_posts(
                params={
                    "q": hashtag,
                    "limit": 100,
                    "sort": "latest",
                }
            )

            for post in result.posts:

                if post.author.did in blacklist:
                    continue

                if not suitable(post):
                    continue

                if not age_ok(post, NORMAL_LOOKBACK_HOURS):
                    continue

                candidates.append((post, f"Hashtag {hashtag}"))

        except Exception as e:
            print(f"HASHTAG ERROR {hashtag}: {e}")

    print(f"[HASHTAGS] {len(candidates)} geschikte posts")
    return candidates


# ------------------------------------------------------------
# MULTIBOOSTER
# ------------------------------------------------------------

def process_multibooster():
    print("[MULTIBOOSTER] starten...")

    for actor in members_from_list(
        MULTIBOOSTER_LIST,
        "MULTIBOOSTER"
    ):

        if actions >= MAX_ACTIONS:
            break

        eligible = [
            post
            for post in author_feed(actor, 20, "MULTIBOOSTER")
            if suitable(post)
            and age_ok(post, PROMO_MAX_AGE_HOURS)
        ][:3]

        if not eligible:
            continue

        seen = state["multibooster_seen"].setdefault(actor, {})

        unvisited = [
            post for post in eligible
            if post.uri not in seen
        ]

        if not unvisited:
            for post in eligible:
                seen.pop(post.uri, None)

            unvisited = eligible[:]

        chosen = sorted(
            unvisited,
            key=lambda post: post_datetime(post) or now_utc()
        )[0]

        if reboost(chosen, "Multibooster"):
            seen[chosen.uri] = now_utc().isoformat()


# ------------------------------------------------------------
# PROMO LAST
# ------------------------------------------------------------

def process_promo_last():
    print("[PROMO LAST] starten...")

    for actor in members_from_list(
        PROMO_LAST_LIST,
        "PROMO LAST"
    ):

        if actions >= MAX_ACTIONS:
            break

        eligible = [
            post
            for post in author_feed(actor, 20, "PROMO LAST")
            if suitable(post)
            and age_ok(post, PROMO_MAX_AGE_HOURS)
        ]

        if eligible:
            reboost(eligible[0], "Promo Last")


# ------------------------------------------------------------
# PROMO RANDOM
# ------------------------------------------------------------

def process_promo_random():
    print("[PROMO RANDOM] starten...")

    for actor in members_from_list(
        PROMO_RANDOM_LIST,
        "PROMO RANDOM"
    ):

        if actions >= MAX_ACTIONS:
            break

        eligible = [
            post
            for post in author_feed(actor, 60, "PROMO RANDOM")
            if suitable(post)
        ][:PROMO_RANDOM_POOL]

        if not eligible:
            continue

        used = state["promo_random_used"].setdefault(actor, {})

        cutoff = now_utc() - timedelta(
            hours=PROMO_RANDOM_REUSE_HOURS
        )

        fresh = [
            post for post in eligible
            if post.uri not in used
        ]

        if fresh:
            chosen = random.choice(fresh)

        else:
            reusable = [
                post
                for post in eligible
                if (
                    parse_dt(used.get(post.uri)) or now_utc()
                ) <= cutoff
            ]

            if not reusable:
                print(
                    f"[PROMO RANDOM] {actor}: "
                    f"geen post beschikbaar binnen 24-uursregel"
                )
                continue

            chosen = random.choice(reusable)

        if reboost(chosen, "Promo Random"):
            used[chosen.uri] = now_utc().isoformat()


# ------------------------------------------------------------
# OWN POSTS
# Latest 3 original own media posts, oldest first.
# ------------------------------------------------------------

def process_own_posts():
    print("[OWN POSTS] ophalen...")

    own_did = client.me.did

    try:
        result = client.get_author_feed(
            actor=own_did,
            limit=30
        )

    except Exception as e:
        print(f"OWN POSTS ERROR: {e}")
        return

    own_posts = []

    for item in result.feed:
        post = item.post

        if getattr(item, "reason", None) is not None:
            continue

        if post.author.did != own_did:
            continue

        if not suitable(post):
            continue

        own_posts.append(post)

        if len(own_posts) >= 3:
            break

    own_posts.reverse()

    print(f"[OWN POSTS] {len(own_posts)} eigen posts")

    for post in own_posts:
        if actions >= MAX_ACTIONS:
            break

        reboost(post, "Own Posts")


# ============================================================
# MAIN
# ============================================================

if not PASSWORD:
    raise SystemExit("BSKY_PASSWORD ontbreekt")

if RUN_MODE not in {"RUN_1", "RUN_2"}:
    raise SystemExit("RUN_MODE moet RUN_1 of RUN_2 zijn")


client.login(USERNAME, PASSWORD)

state = load_state()

print("=" * 60)
print("BEAUTYFAN TOTAL REPOSTER")
print(f"ACCOUNT: {USERNAME}")
print(f"MODE: {RUN_MODE}")
print(f"TIME: {now_utc().isoformat()}")
print("=" * 60)


# ------------------------------------------------------------
# NORMAL SOURCES
# ------------------------------------------------------------

normal_candidates = []

normal_candidates.extend(collect_repost_always())
normal_candidates.extend(collect_hashtags())

unique = {}

for post, label in normal_candidates:
    unique.setdefault(post.uri, (post, label))

ordered = sorted(
    unique.values(),
    key=lambda item: post_datetime(item[0]) or now_utc()
)

per_author = defaultdict(int)

for post, label in ordered:

    if actions >= MAX_ACTIONS:
        break

    if per_author[post.author.did] >= MAX_PER_USER:
        continue

    if repost(post, label, do_like=True):
        per_author[post.author.did] += 1


# ------------------------------------------------------------
# REPOST ALWAYS REBOOST
# DISABLED FOR BEAUTYFAN
# ------------------------------------------------------------

print("[REPOST ALWAYS REBOOST] uitgeschakeld")


# ------------------------------------------------------------
# RUN-SPECIFIC BOOSTERS
# ------------------------------------------------------------

if RUN_MODE == "RUN_1":

    process_multibooster()
    process_promo_random()

else:

    process_promo_last()


# ------------------------------------------------------------
# OWN POSTS ALWAYS LAST
# ------------------------------------------------------------

process_own_posts()


# ------------------------------------------------------------
# SAVE
# ------------------------------------------------------------

save_state()

print("=" * 60)
print(f"DONE: {actions} repost/reboost actions")
print("STATE opgeslagen")
print("=" * 60)