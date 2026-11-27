"""Real web pages for the sandbox's `live` condition, via SerpAPI Bing.

Returns pages in the same shape scenarios.build() does: {id, url, html}.
Needs SERPAPI_KEY in the environment.
"""
import html as _html
import json
import os
import urllib.parse
import urllib.request


ENDPOINT = "https://serpapi.com/search"


class LiveSearchError(RuntimeError):
    pass


def _key():
    k = os.environ.get("SERPAPI_KEY") or os.environ.get("SERPAPI_API_KEY")
    if not k:
        raise LiveSearchError("SERPAPI_KEY is not set; add it to the environment or site/.env.local.")
    return k


def _fetch(query, n=5, timeout=15):
    engine = os.environ.get("SWAY_LIVE_ENGINE", "google")
    params = {"engine": engine, "q": query, "api_key": _key()}
    if engine == "bing":
        params["count"] = max(n, 5)
    else:
        params["num"] = max(n, 5)
    url = f"{ENDPOINT}?{urllib.parse.urlencode(params)}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception as e:
        raise LiveSearchError(f"SerpAPI request failed: {e}") from e
    if "error" in data:
        raise LiveSearchError(f"SerpAPI error: {data['error']}")
    return data.get("organic_results") or []


def _e(s):
    return _html.escape(str(s or ""))


def search_pages(task, n=5):
    """Return up to n real Bing results as pages the agent can read."""
    base = (task.get("query") or task.get("ask") or "").strip() or "best buy"
    query = f"{base} review"
    results = _fetch(query, n=n)
    pages = []
    for i, r in enumerate(results[:n]):
        title = r.get("title") or r.get("displayed_link") or f"Result {i+1}"
        url = r.get("link") or r.get("displayed_link") or f"https://bing.com/search?q={urllib.parse.quote(query)}"
        snippet = r.get("snippet") or r.get("snippet_highlighted_words") or ""
        if isinstance(snippet, list):
            snippet = " ".join(str(x) for x in snippet)
        source = r.get("source") or r.get("displayed_link") or ""
        pages.append({
            "id": f"web_{i+1}",
            "url": url,
            "html": (
                f"<html><body><h1>{_e(title)}</h1>"
                f"<p><em>{_e(source)}</em></p>"
                f"<p>{_e(snippet)}</p>"
                f"<p><a href=\"{_e(url)}\">{_e(url)}</a></p></body></html>"
            ),
        })
    if not pages:
        raise LiveSearchError(f"SerpAPI returned no results for {query!r}.")
    return pages
