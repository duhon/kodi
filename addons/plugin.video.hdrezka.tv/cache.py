import json
import os
import sqlite3
import time

import xbmcaddon
import xbmcvfs


class Cache:
    """Tiny sqlite-backed key/value cache with per-entry TTL, stored in the addon profile."""

    def __init__(self, addon_id):
        profile = xbmcvfs.translatePath(xbmcaddon.Addon(addon_id).getAddonInfo('profile'))
        if not xbmcvfs.exists(profile):
            xbmcvfs.mkdirs(profile)
        self._conn = sqlite3.connect(os.path.join(profile, 'cache.sqlite'), timeout=5)
        self._conn.execute('CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, value TEXT, expires REAL)')
        self._conn.commit()

    def get(self, key):
        try:
            row = self._conn.execute('SELECT value, expires FROM cache WHERE key = ?', (key,)).fetchone()
            if not row:
                return None
            value, expires = row
            if expires and expires < time.time():
                return None
            return json.loads(value)
        except Exception:
            return None

    def set(self, key, value, ttl):
        try:
            expires = time.time() + ttl if ttl else 0
            self._conn.execute(
                'REPLACE INTO cache (key, value, expires) VALUES (?, ?, ?)',
                (key, json.dumps(value), expires),
            )
            self._conn.commit()
        except Exception:
            pass


class _NullCache:
    """No-op fallback used when the sqlite cache can't be created — browsing still works, just uncached."""

    def get(self, key):
        return None

    def set(self, key, value, ttl):
        pass


def create(addon_id):
    try:
        return Cache(addon_id)
    except Exception:
        return _NullCache()
