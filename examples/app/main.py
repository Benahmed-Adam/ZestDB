"""A link shortener on ZestDB: a web page, a JSON API and redirects that count their clicks.

Keys: `link:<code>` holds the URL, `clicks:<code>` its click counter; both expire together when the link has a TTL.
"""
import html
import json
import os
import re
import secrets
from urllib.parse import urlparse

from fastapi import FastAPI, Form, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from zest import Zest, ZestError, quote

KEY_NOT_FOUND = 200
KEY_EXISTS = 207
CODE = re.compile(r"[A-Za-z0-9_-]{1,32}")  # codes come from URLs: nothing else may reach a command

db = Zest(os.environ.get("ZEST_HOST", "127.0.0.1"), int(os.environ.get("ZEST_PORT", "7321")),
          os.environ.get("ZEST_USER", "app"), os.environ.get("ZEST_PASSWORD", "app-secret"))
app = FastAPI(title="ZestDB link shortener")


class NewLink(BaseModel):
    url: str
    ttl: int | None = Field(default=None, gt=0, description="seconds before the link expires")


def check_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(422, "the URL must start with http:// or https://")
    return url


def check_code(code: str) -> str:
    if not CODE.fullmatch(code):
        raise HTTPException(404, "no such link")
    return code


def create(url: str, ttl: int | None) -> str:
    check_url(url)
    if ttl is not None and ttl <= 0:
        raise HTTPException(422, "the TTL must be a positive number of seconds")
    while True:
        code = secrets.token_urlsafe(4)
        if db.run(f"setnx link:{code} {quote(url)}", ok=(0, KEY_EXISTS))["code"] == 0:
            break
    if ttl:
        db.batch([f"expire link:{code} {ttl}", f'setex clicks:{code} {ttl} "0"'])
    else:
        db.run(f'set clicks:{code} "0"')
    return code


def describe(code: str) -> dict:
    check_code(code)
    url, clicks, ttl = db.batch([f"get link:{code}", f"get clicks:{code}", f"ttl link:{code}"])
    if url["code"] == KEY_NOT_FOUND:
        raise HTTPException(404, "no such link")
    return {"code": code, "url": url["response"], "clicks": int(clicks["response"] or 0), "ttl": int(ttl["response"])}


def codes(limit: int = 50) -> list[str]:
    keys = db.run(f"keys sw link: lim {limit}")["response"]
    keys = json.loads(keys) if isinstance(keys, str) else keys
    return [k.removeprefix("link:") for k in keys or []]


@app.post("/api/links", status_code=201)
def api_create(link: NewLink) -> dict:
    return describe(create(link.url, link.ttl))


@app.get("/api/links")
def api_list() -> list[dict]:
    return [describe(code) for code in codes()]


@app.get("/api/links/{code}")
def api_get(code: str) -> dict:
    return describe(code)


@app.delete("/api/links/{code}", status_code=204)
def api_delete(code: str) -> None:
    check_code(code)
    if db.batch([f"del link:{code}", f"del clicks:{code}"])[0]["code"] == KEY_NOT_FOUND:
        raise HTTPException(404, "no such link")


@app.get("/api/stats")
def api_stats() -> dict:
    """The database summary, replication state included."""
    info = db.run("info")["response"]
    return json.loads(info) if isinstance(info, str) else info


@app.get("/", response_class=HTMLResponse)
def home() -> str:
    rows = []
    for code in codes():
        try:
            link = describe(code)
        except HTTPException:  # expired between `keys` and `get`
            continue
        expires = "never" if link["ttl"] < 0 else f"in {link['ttl']} s"
        rows.append(f"<tr><td><a href='/{code}'>/{code}</a></td><td>{html.escape(link['url'])}</td>"
                    f"<td>{link['clicks']}</td><td>{expires}</td></tr>")
    return f"""<!doctype html><html><head><meta charset="utf-8"><title>ZestDB links</title>
<style>body{{font-family:sans-serif;max-width:52rem;margin:2rem auto;padding:0 1rem}}
table{{width:100%;border-collapse:collapse}}td,th{{text-align:left;padding:.4rem;border-bottom:1px solid #ddd}}
input{{padding:.4rem}}</style></head><body>
<h1>Link shortener</h1>
<form method="post" action="/links">
  <input name="url" type="url" placeholder="https://example.com" required size="40">
  <input name="ttl" type="number" min="1" placeholder="TTL (s), optional">
  <button>Shorten</button>
</form>
<table><tr><th>Link</th><th>Target</th><th>Clicks</th><th>Expires</th></tr>{''.join(rows)}</table>
<p><a href="/docs">API</a></p></body></html>"""


@app.post("/links")
def form_create(url: str = Form(...), ttl: str = Form("")) -> RedirectResponse:
    if ttl.strip() and not ttl.strip().isdigit():
        raise HTTPException(422, "the TTL must be a positive number of seconds")
    create(url, int(ttl) if ttl.strip() else None)
    return RedirectResponse("/", status_code=303)


@app.get("/{code}")
def follow(code: str) -> RedirectResponse:
    check_code(code)
    url = db.run(f"get link:{code}", ok=(0, KEY_NOT_FOUND))
    if url["code"] == KEY_NOT_FOUND:
        raise HTTPException(404, "no such link")
    db.run(f"incr clicks:{code}")
    return RedirectResponse(url["response"], status_code=307)


@app.exception_handler(ZestError)
def zest_error(_, error: ZestError) -> JSONResponse:
    return JSONResponse({"detail": f"ZestDB returned code {error.code}"}, status_code=502)
