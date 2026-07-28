import hashlib
import json
import re
import time
from contextlib import contextmanager
from urllib.parse import urlsplit

from requests.cookies import cookiejar_from_dict

import xbmc


def log(msg, level=xbmc.LOGINFO):
    xbmc.log(f'hdrezka: {msg}', level)


ANUBIS_CHALLENGE_RE = re.compile(r'<script id="anubis_challenge" type="application/json">(.*?)</script>', re.DOTALL)
ANUBIS_BASE_PREFIX_RE = re.compile(r'<script id="anubis_base_prefix" type="application/json">(.*?)</script>', re.DOTALL)
ANUBIS_PASS_PATH = '/.within.website/x/cmd/anubis/api/pass-challenge'
ANUBIS_MAX_NONCE = 5_000_000
ANUBIS_COOKIE_PREFIX = 'techaro.lol'


def is_anubis_challenge(text):
    return 'id="anubis_challenge"' in text


def dump_anubis_cookies(cookies):
    return json.dumps({c.name: c.value for c in cookies if c.name.startswith(ANUBIS_COOKIE_PREFIX)})


def apply_anubis_cookies(session, src, domain):
    if not src:
        return
    for name, value in json.loads(src).items():
        session.cookies.set(name, value, domain=domain)


def _solve_anubis_pow(random_data, difficulty):
    prefix_bytes = difficulty // 2
    check_nibble = difficulty % 2 != 0
    nonce = 0
    while nonce < ANUBIS_MAX_NONCE:
        digest = hashlib.sha256(f'{random_data}{nonce}'.encode()).digest()
        if digest[:prefix_bytes] == b'\x00' * prefix_bytes and (not check_nibble or digest[prefix_bytes] >> 4 == 0):
            return digest.hex(), nonce
        nonce += 1
    raise ValueError(f'anubis: no solution found under {ANUBIS_MAX_NONCE} nonces (difficulty={difficulty})')


def solve_anubis(session, url, text):
    """Solves the Anubis anti-bot proof-of-work challenge (see hdrezka.website) and stores
    the resulting auth cookie in `session`, so the next request on the same site passes through.
    """
    match = ANUBIS_CHALLENGE_RE.search(text)
    if not match:
        return False

    payload = json.loads(match.group(1))
    challenge = payload['challenge']
    difficulty = payload['rules']['difficulty']

    base_prefix_match = ANUBIS_BASE_PREFIX_RE.search(text)
    base_prefix = json.loads(base_prefix_match.group(1)) if base_prefix_match else ''

    started = time.time()
    try:
        response_hash, nonce = _solve_anubis_pow(challenge['randomData'], difficulty)
    except ValueError as ex:
        log(f'anubis: fault solving challenge: {ex}')
        return False
    elapsed_ms = int((time.time() - started) * 1000)

    log(f'anubis: solved challenge {challenge["id"]} nonce={nonce} in {elapsed_ms}ms')

    origin = urlsplit(url)
    pass_url = f'{origin.scheme}://{origin.netloc}{base_prefix}{ANUBIS_PASS_PATH}'
    session.get(
        pass_url,
        params={
            'id': challenge['id'],
            'response': response_hash,
            'nonce': nonce,
            'redir': url,
            'elapsedTime': elapsed_ms,
        },
    )
    return True

@contextmanager
def busy_dialog():
    xbmc.executebuiltin('ActivateWindow(busydialognocancel)')
    try:
        yield
    finally:
        xbmc.executebuiltin('Dialog.Close(busydialognocancel)')


def get_media_attributes(source):
    items = source.split(',')
    if len(items) == 3:
        year, country, genre = items
    else:
        year, genre = items
        country = 'Unknown'
    return year, country, genre


def color_rating(rating):
    if not rating:
        return ''
    rating = float(rating)
    if 0 <= rating < 5:
        return '[COLOR=red][%s][/COLOR]' % rating
    elif 5 <= rating < 7:
        return '[COLOR=yellow][%s][/COLOR]' % rating
    elif rating >= 7:
        return '[COLOR=green][%s][/COLOR]' % rating


def built_title(name, country_years, **kwargs):
    colored_rating = color_rating(kwargs["rating"]["site"])
    colored_info = f'[COLOR=55FFFFFF]{kwargs["age_limit"]} ({country_years})[/COLOR]'
    return f'{name} {colored_rating} {colored_info}'

def dump_cookies(cookies):
    return json.dumps(dict(cookies))

def load_cookies(src):
    return cookiejar_from_dict(json.loads(src))

def get_subtitles(response):
    subtitles = None
    try:
        subtitles = response["subtitle"].split(',')
        for si in range(len(subtitles)):
            parts = subtitles[si].split(']')
            subtitles[si] = parts[1].replace("\/", "/")
    except Exception as ex:
        log(f'fault decode subtitles ex: {ex}')
    return subtitles

def set_item_subtitles(item, subtitles):
    if subtitles:
        if not isinstance(subtitles, list):
            subtitles = [ subtitles ]

        item.setSubtitles(subtitles) 
