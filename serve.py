"""Production entry point: `python serve.py`.

Reads the port from $PORT (set by Railway) so the start command doesn't depend
on shell variable expansion. One worker on purpose: the nightly scheduler and
the sync/tailoring job threads live in this process.
"""
import os

import uvicorn

if __name__ == "__main__":
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8000")),
        workers=1,
        proxy_headers=True,  # trust X-Forwarded-* from Railway's proxy
        forwarded_allow_ips="*",
    )
