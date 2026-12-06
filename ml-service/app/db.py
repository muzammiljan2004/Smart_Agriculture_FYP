import os
from functools import lru_cache

import httpx
from dotenv import load_dotenv
from supabase import create_client, Client
from supabase.lib.client_options import SyncClientOptions

load_dotenv()


@lru_cache(maxsize=1)
def db() -> Client:
    """Supabase client with the service_role key.

    service_role BYPASSES RLS -- that is the point: this service writes
    satellite_features and predictions, which no farmer is allowed to write
    (see the migration). It also means this key must never reach /frontend.

    Lazy so that /predict works without Supabase configured at all.

    HTTP/1.1, not postgrest's default HTTP/2. This one client is shared by
    every FastAPI worker thread, and on Windows concurrent requests over the
    single multiplexed HTTP/2 connection failed with httpx.ReadError
    "[WinError 10035] A non-blocking socket operation could not be completed
    immediately". HTTP/1.1 gives each concurrent request its own pooled
    connection.
    """
    return create_client(
        os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_ROLE_KEY"],
        options=SyncClientOptions(httpx_client=httpx.Client(
            http2=False, timeout=httpx.Timeout(120.0), follow_redirects=True)),
    )
