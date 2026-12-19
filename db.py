import os
import threading
import time

import psycopg
from psycopg_pool import ConnectionPool

# guide_cache holds guides the server generated itself. Only /api/generate-intel
# writes to it, so nothing a visitor sends can change what other visitors are served.
SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS saved_itineraries (
        id SERIAL PRIMARY KEY,
        destination VARCHAR(255) NOT NULL,
        trip_days INTEGER DEFAULT 0,
        itinerary_text TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS trip_chats (
        id SERIAL PRIMARY KEY,
        trip_id INTEGER REFERENCES saved_itineraries(id) ON DELETE CASCADE,
        role VARCHAR(50) NOT NULL,
        content TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS guide_cache (
        destination_key VARCHAR(100) NOT NULL,
        month VARCHAR(9) NOT NULL,
        guide_text TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (destination_key, month)
    )
    """,
    # One row per request counted against a rate limit (see consume_rate_limit). Rows older than the window are
    # deleted on every check, so visitors' addresses are kept for an hour at most.
    """
    CREATE TABLE IF NOT EXISTS rate_limit_hits (
        scope VARCHAR(30) NOT NULL,
        key VARCHAR(100) NOT NULL,
        hit_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    "CREATE INDEX IF NOT EXISTS rate_limit_hits_lookup ON rate_limit_hits (scope, key, hit_at)",
    "CREATE INDEX IF NOT EXISTS rate_limit_hits_age ON rate_limit_hits (hit_at)",
    # Only the API reads and writes these tables, connecting as their owner,
    # which row-level security doesn't restrict. Switching it on with no
    # policies, and revoking Supabase's API roles, keeps the public REST API
    # (anyone with the project URL and anon key) from reading or changing them.
    """
    DO $$
    DECLARE
        tbl text;
        seq text;
        api_roles text;
    BEGIN
        SELECT string_agg(quote_ident(rolname), ', ') INTO api_roles
        FROM pg_roles WHERE rolname IN ('anon', 'authenticated');
        FOREACH tbl IN ARRAY ARRAY['saved_itineraries', 'trip_chats', 'guide_cache', 'rate_limit_hits'] LOOP
            EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', tbl);
            IF api_roles IS NOT NULL THEN
                EXECUTE format('REVOKE ALL ON TABLE %I FROM %s', tbl, api_roles);
                -- Says so explicitly (and satisfies Supabase's advisor): a
                -- restrictive policy can't be widened by any policy added later.
                EXECUTE format('DROP POLICY IF EXISTS "No public access" ON %I', tbl);
                EXECUTE format('CREATE POLICY "No public access" ON %I AS RESTRICTIVE FOR ALL TO %s USING (false) WITH CHECK (false)', tbl, api_roles);
                seq := NULL;
                IF EXISTS (SELECT 1 FROM information_schema.columns
                           WHERE table_schema = current_schema() AND table_name = tbl AND column_name = 'id') THEN
                    seq := pg_get_serial_sequence(tbl, 'id');
                END IF;
                IF seq IS NOT NULL THEN
                    EXECUTE format('REVOKE ALL ON SEQUENCE %s FROM %s', seq, api_roles);
                END IF;
            END IF;
        END LOOP;
    END $$
    """,
]


def _connect():
    db_url = os.getenv('DATABASE_URL')
    if not db_url:
        return None
    # Supabase needs TLS; a URL that sets its own sslmode (e.g. local tests) wins.
    options = {} if 'sslmode=' in db_url else {'sslmode': 'require'}
    # Connecting through Supabase's pooler occasionally fails on the first try,
    # so try once more. Only connecting is retried, never a query, so nothing
    # can be written twice.
    try:
        return psycopg.connect(db_url, connect_timeout=10, **options)
    except psycopg.OperationalError:
        time.sleep(0.5)
        return psycopg.connect(db_url, connect_timeout=10, **options)


def get_connection():
    """A raw connection or None. Callers must close it."""
    try:
        return _connect()
    except Exception:
        return None


# 19 Dec 2026: queries share a small pool of connections instead of opening a new one each time. A request made
# several queries (rate limit, cache lookup, save), and every fresh connection to Supabase cost a TLS handshake
# and a sign-in. Connections are checked before they are handed out, so one the server or the pooler closed while
# the API slept is replaced, not used; idle ones are closed after 5 minutes, all of them after 30.
POOL_MAX = 4
_pool = None
_pool_url = None
_pool_lock = threading.Lock()


def _pool_kwargs(db_url):
    # Supabase needs TLS; a URL that sets its own sslmode (e.g. local tests) wins.
    return {'connect_timeout': 10, **({} if 'sslmode=' in db_url else {'sslmode': 'require'})}


def _get_pool():
    """The shared pool for DATABASE_URL, created on first use (and again if DATABASE_URL changes)."""
    global _pool, _pool_url
    db_url = os.getenv('DATABASE_URL')
    if not db_url:
        return None
    with _pool_lock:
        if _pool is None or _pool_url != db_url:
            if _pool is not None:
                _pool.close()
            _pool = ConnectionPool(db_url, kwargs=_pool_kwargs(db_url), min_size=0, max_size=POOL_MAX,
                                   max_idle=300, max_lifetime=1800, timeout=15,
                                   check=ConnectionPool.check_connection, open=True)
            _pool_url = db_url
        return _pool


def close_pool():
    global _pool, _pool_url
    with _pool_lock:
        if _pool is not None:
            _pool.close()
        _pool, _pool_url = None, None


def _pooled():
    pool = _get_pool()
    if pool is None:
        raise RuntimeError('DATABASE_URL not configured')
    return pool.connection()  # commits on success, rolls back on error, then goes back to the pool


def _run(query, params=None, fetch=None):
    """Run one statement on a pooled connection."""
    with _pooled() as conn:
        with conn.cursor() as cur:
            cur.execute(query, params)
            if fetch == 'one':
                return cur.fetchone()
            if fetch == 'all':
                return cur.fetchall()
            return cur.rowcount


def ensure_schema():
    conn = _connect()
    if conn is None:
        raise RuntimeError('DATABASE_URL not configured')
    with conn:
        with conn.cursor() as cur:
            for statement in SCHEMA:
                cur.execute(statement)


def destination_key(destination):
    return ' '.join(destination.split()).lower()


# --- Server-generated guide cache ----------------------------------------------------

def cache_max_age_days():
    try:
        return max(1, int(os.getenv('CACHE_MAX_AGE_DAYS', '90')))
    except ValueError:
        return 90


def get_cached_guide(destination, month):
    """The cached guide, unless it's older than CACHE_MAX_AGE_DAYS (default 90):
    scams, transport and restaurants change, so old guides are regenerated."""
    row = _run(
        """
        SELECT guide_text FROM guide_cache
        WHERE destination_key = %s AND month = %s
          AND created_at > CURRENT_TIMESTAMP - make_interval(days => %s)
        """,
        (destination_key(destination), month, cache_max_age_days()), fetch='one')
    return row[0] if row else None


def cache_guide(destination, month, text):
    _run(
        """
        INSERT INTO guide_cache (destination_key, month, guide_text) VALUES (%s, %s, %s)
        ON CONFLICT (destination_key, month)
        DO UPDATE SET guide_text = EXCLUDED.guide_text, created_at = CURRENT_TIMESTAMP
        """,
        (destination_key(destination), month, text))


# --- Rate limits -----------------------------------------------------------------------------

GLOBAL_KEY = '*'


def consume_rate_limit(scope, key, limit, global_limit, window_seconds):
    """Counts one request for this visitor (key) and for everyone together, unless either allowance is used up.

    Returns True (and records the request) if both the visitor's limit and the global limit allow it, else False
    and nothing is recorded. The limits live in Postgres, so they survive restarts and are shared by every
    instance. A lock per scope makes the check and the insert one step, so parallel requests can't both take
    the last place. Hits older than the window are deleted here, so the table stays small."""
    with _pooled() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"rate_limit:{scope}",))
            cur.execute("DELETE FROM rate_limit_hits WHERE hit_at < CURRENT_TIMESTAMP - make_interval(secs => %s)",
                        (window_seconds,))
            cur.execute(
                "SELECT count(*) FILTER (WHERE key = %s), count(*) FILTER (WHERE key = %s) "
                "FROM rate_limit_hits WHERE scope = %s",
                (key, GLOBAL_KEY, scope))
            visitor_hits, all_hits = cur.fetchone()
            if visitor_hits >= limit or all_hits >= global_limit:
                return False
            cur.execute("INSERT INTO rate_limit_hits (scope, key) VALUES (%s, %s), (%s, %s)",
                        (scope, key, scope, GLOBAL_KEY))
            return True


# --- Shared saved trips --------------------------------------------------------------------

def save_itinerary(dest, month, text):
    row = _run(
        "INSERT INTO saved_itineraries (destination, trip_days, itinerary_text) VALUES (%s, %s, %s) RETURNING id",
        (f"{dest} [{month}]", 0, text), fetch='one')
    return row[0]


def find_saved_itinerary(dest, month, text):
    """The id of a saved trip with exactly this destination, month and guide, or None."""
    row = _run(
        "SELECT id FROM saved_itineraries WHERE destination = %s AND itinerary_text = %s ORDER BY id DESC LIMIT 1",
        (f"{dest} [{month}]", text), fetch='one')
    return row[0] if row else None


def update_itinerary(trip_id, new_text):
    return _run("UPDATE saved_itineraries SET itinerary_text = %s WHERE id = %s", (new_text, trip_id))


def delete_itinerary(trip_id):
    return _run("DELETE FROM saved_itineraries WHERE id = %s", (trip_id,))


def get_history(limit=200):
    return _run(
        # The fourth column: written in the checked format (a Scams section of its own, as maps.is_current_format).
        "SELECT id, destination, created_at, itinerary_text ~ '(^|\n)##[ \t]+Scams' FROM saved_itineraries "
        "ORDER BY created_at DESC LIMIT %s",
        (limit,), fetch='all')


def get_itinerary_details(trip_id):
    return _run("SELECT destination, itinerary_text, created_at FROM saved_itineraries WHERE id = %s", (trip_id,), fetch='one')
