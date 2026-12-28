"""Vercel WSGI entry point for the IMDb scraper."""
import hmac
import os

import bottle
import routes

app = bottle.default_app()


@app.hook("before_request")
def require_api_key():
    expected = os.environ.get("IMDB_API_KEY")
    supplied = bottle.request.get_header("X-API-Key", "")
    if not expected or not hmac.compare_digest(supplied.encode(), expected.encode()):
        raise bottle.HTTPResponse(
            '{"error":"Unauthorized"}', status=401,
            headers={"Content-Type": "application/json", "Cache-Control": "no-store"},
        )


@app.hook("after_request")
def prevent_shared_caching():
    bottle.response.set_header("Cache-Control", "private, no-store")
