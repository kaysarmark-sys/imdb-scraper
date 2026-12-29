"""Vercel WSGI entry point for the IMDb scraper."""
import hmac
import os
import re
import time

import bottle
import routes
from imdb import fetch, parsers, queries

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


# NuTV's typeahead verifies IMDb's content flags before returning any title.

CATALOG_TYPES = {"short", "tvShort", "movie", "tvMovie", "tvSeries", "tvMiniSeries"}
CATALOG_FIELDS = queries.TITLE_CARD.replace("genres(limit: 3)", "genres") + """
fragment CatalogCard on Title {
  ...TitleCard
  isAdult
  certificate { rating }
}
"""


def catalog_card(node):
    if not node or node.get("isAdult") is not False:
        return None
    if parsers._dig(node, "titleType", "id") not in CATALOG_TYPES:
        return None
    if parsers._dig(node, "certificate", "rating") in ("XXX", "X", "TV-X"):
        return None
    card = parsers._title_card(node)
    if not card or "Adult" in card["genres"]:
        return None
    return card


_charts = {}


def chart_matches(country, matches):
    cached = _charts.get(country)
    if not cached or cached[0] < time.monotonic():
        data = fetch.fetch_graphql(CATALOG_FIELDS + """
            query CatalogCharts {
              movies: chartTitles(first: 250, chart: {chartType: TOP_RATED_MOVIES}) { edges { node { ...CatalogCard } } }
              shows: chartTitles(first: 250, chart: {chartType: TOP_RATED_TV_SHOWS}) { edges { node { ...CatalogCard } } }
            }""", {}, country=country)
        cards = [catalog_card(edge["node"]) for chart in data.values() for edge in chart["edges"]]
        cached = (time.monotonic() + 1800, [card for card in cards if card])
        _charts[country] = cached
    return [card for card in cached[1] if matches(card)]


def person_works(person_id, country, types, after=None):
    data = fetch.fetch_graphql(CATALOG_FIELDS + """
        query PersonWorks($id: ID!, $after: ID) {
          name(id: $id) {
            knownFor(first: 8) { edges { node { title { ...CatalogCard } } } }
            credits(first: 100, after: $after, filter: { categories: ["actor", "actress", "director", "writer", "producer"] }) {
              pageInfo { hasNextPage endCursor }
              edges { node { title { ...CatalogCard } } }
            }
          }
        }""", {"id": queries.normalize_person_id(person_id), "after": after}, country=country)
    person = data.get("name") or {}
    credits = person.get("credits") or {}
    edges = [] if after else person.get("knownFor", {}).get("edges", [])
    works = {}
    for edge in edges + credits.get("edges", []):
        card = catalog_card(parsers._dig(edge, "node", "title"))
        if card and card["image"] and card["type"] in types:
            works[card["id"]] = card
    cursor = parsers._pagination(credits)["next_cursor"]
    return list(works.values()), f"person:{person_id}:{cursor}" if cursor and cursor != after else None


def catalog_search(query, country, cursor=None, kind=None):
    country = queries.normalize_country(country)
    words = re.findall(r"[^\W_]+", query.casefold())
    if not words:
        return {"results": [], "people": [], "known_for": []}

    def matches(item):
        parts = re.findall(r"[^\W_]+", (item.get("title") or item.get("name") or "").casefold())
        return all(any(part.startswith(word) for part in parts) for word in words)

    types = [*queries.TITLE_TYPE_IDS["movie"], "short", "tvShort"] if kind == "movie" else queries.TITLE_TYPE_IDS.get(kind, sorted(CATALOG_TYPES))
    if cursor and cursor.startswith("person:"):
        _, person_id, after = cursor.split(":", 2)
        works, next_cursor = person_works(person_id, country, types, after)
        return {"results": works, "people": [], "known_for": [], "next_cursor": next_cursor}
    suggestions = [] if cursor else [item for item in routes.autocomplete(query, country)["results"] if matches(item)]
    people = [item for item in suggestions if item["type"] == "person"]
    ids = [item["id"] for item in suggestions if item["type"] in types]
    cards = []
    if ids:
        data = fetch.fetch_graphql(CATALOG_FIELDS + """
            query SuggestedTitles($ids: [ID!]!) {
              titles(ids: $ids) { ...CatalogCard }
            }""", {"ids": ids}, country=country)
        by_id = {node["id"]: catalog_card(node) for node in data.get("titles", []) if node}
        cards = [by_id[key] for key in ids if by_id.get(key)]
    constraints = {
        "titleTextConstraint": {"searchTerm": query},
        "titleTypeConstraint": {"anyTitleTypeIds": types},
    }
    if len(query) <= 4:
        minimum = 1000 if len(query) <= 2 else 100
        constraints["userRatingsConstraint"] = {"ratingsCountRange": {"min": minimum}}
    variables = {"constraints": constraints, "sort": queries.SEARCH_SORTS["rating"], "after": cursor}
    data = fetch.fetch_graphql(CATALOG_FIELDS + """
        query CatalogSearch($constraints: AdvancedTitleSearchConstraints!, $sort: AdvancedTitleSearchSort, $after: String) {
          advancedTitleSearch(first: 50, constraints: $constraints, sort: $sort, after: $after) {
            pageInfo { hasNextPage endCursor }
            edges { node { title { ...CatalogCard } } }
          }
        }""", variables, country=country)
    search = data["advancedTitleSearch"]
    cards.extend(catalog_card(edge["node"]["title"]) for edge in search["edges"])
    if not cursor and len(query) <= 4:
        try:
            cards.extend(chart_matches(country, matches))
        except fetch.ImdbUpstreamError:
            pass
    matches_found = {card["id"]: card for card in cards if card and card["image"] and matches(card)
                     and card["type"] in types}

    def rank(card):
        rating = card["rating"] or {}
        return (card["title"].casefold() == query.casefold(), rating.get("value") or 0, rating.get("vote_count") or 0)

    works = []
    if people and len(query) >= 3 and not any(card["title"].casefold() == query.casefold() for card in matches_found.values()):
        person = next((p for p in people if p["name"].casefold() == query.casefold()), None)
        if not person and (not matches_found or " " in query):
            person = next((p for p in people if p["name"].casefold().startswith(query.casefold())), people[0])
        if person:
            try:
                works, next_cursor = person_works(person["id"], country, types)
            except fetch.ImdbUpstreamError:
                works, next_cursor = [], None
            return {"results": sorted(matches_found.values(), key=rank, reverse=True), "people": people,
                    "known_for": works, "next_cursor": next_cursor}
    page = search["pageInfo"]
    return {"results": sorted(matches_found.values(), key=rank, reverse=True), "people": people,
            "known_for": works, "next_cursor": page["endCursor"] if page["hasNextPage"] else None}


@app.get("/nutv/search")
def search_catalog():
    query, error = routes.required("query")
    if error:
        return error
    return routes.call("nutv/search", lambda: catalog_search(
        query, routes.q("country"), routes.q("cursor"), routes.q("type")))


VIDEO_FIELDS = """
fragment NuTvVideo on Video {
  id
  name { value }
  contentType { id }
  runtime { value }
  thumbnail { url }
  playbackURLs { videoMimeType videoDefinition url }
}
query NuTvVideos($id: ID!) {
  title(id: $id) {
    id
    latestTrailer { ...NuTvVideo }
    primaryVideos(first: 100) { edges { node { ...NuTvVideo } } }
  }
}
"""


def title_videos(title_id, country):
    title_id = queries.normalize_title_id(title_id)
    data = fetch.fetch_graphql(VIDEO_FIELDS, {"id": title_id}, country=queries.normalize_country(country))
    title = data.get("title")
    if not title:
        raise fetch.ImdbNotFound()
    primary = [edge["node"] for edge in title["primaryVideos"]["edges"] if edge.get("node")]
    featured = primary[0]["id"] if primary else None
    videos = primary + [title.get("latestTrailer")]
    clips = {}
    for video in videos:
        if not video or video["id"] in clips:
            continue
        kind = (parsers._dig(video, "contentType", "id") or "").split(".")[-1]
        name = parsers._dig(video, "name", "value") or ""
        if kind in ("featurette", "interview", "behindthescenes") or re.search(
                r"behind[ -]the[ -]scenes|\binterviews?\b|\bfeaturette\b", name, re.I):
            kind = "bonus"
        elif kind not in ("trailer", "promotional", "clip"):
            continue
        sources = video.get("playbackURLs") or []
        stream = next((item for definition in ("DEF_1080p", "DEF_720p", "DEF_AUTO", "DEF_480p", "DEF_SD")
                       for item in sources if item["videoDefinition"] == definition and item.get("url")
                       and item["videoMimeType"] in ("MP4", "M3U8")), None)
        if stream:
            clips[video["id"]] = {
                "id": video["id"], "title": name, "kind": kind,
                "duration_seconds": parsers._dig(video, "runtime", "value"),
                "thumbnail": parsers._dig(video, "thumbnail", "url"),
                "url": stream["url"], "format": stream["videoMimeType"].lower(),
            }
    return {"id": title_id, "featured_id": featured, "videos": list(clips.values())}


@app.get("/title/videos")
def videos_route():
    title, error = routes.required("title_id")
    if error:
        return error
    return routes.call("title/videos", lambda: title_videos(title, routes.q("country")))
