"""Vercel WSGI entry point for the IMDb scraper."""
import hmac
import os
import re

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

CATALOG_TYPES = {"movie", "tvMovie", "tvSeries", "tvMiniSeries"}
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
    if not card or {"Adult", "Short"}.intersection(card["genres"]):
        return None
    return card


def catalog_search(query, country):
    country = queries.normalize_country(country)
    words = re.findall(r"[^\W_]+", query.casefold())
    if not words:
        return {"results": [], "people": [], "known_for": []}

    def matches(item):
        parts = re.findall(r"[^\W_]+", (item.get("title") or item.get("name") or "").casefold())
        return all(any(part.startswith(word) for part in parts) for word in words)

    suggestions = [item for item in routes.autocomplete(query, country)["results"] if matches(item)]
    people = [item for item in suggestions if item["type"] == "person"]
    ids = [item["id"] for item in suggestions if item["type"] in CATALOG_TYPES]
    names = [p["id"] for p in people if p["name"].casefold() == query.casefold()]
    cards = []
    works = []
    if ids or names:
        data = fetch.fetch_graphql(CATALOG_FIELDS + """
            query SuggestedTitles($ids: [ID!]!, $names: [ID!]!, $hasTitles: Boolean!, $hasNames: Boolean!) {
              titles(ids: $ids) @include(if: $hasTitles) { ...CatalogCard }
              names(ids: $names) @include(if: $hasNames) {
                knownFor(first: 8) { edges { node { title { ...CatalogCard } } } }
              }
            }""", {"ids": ids, "names": names, "hasTitles": bool(ids), "hasNames": bool(names)}, country=country)
        by_id = {node["id"]: catalog_card(node) for node in data.get("titles", []) if node}
        cards = [by_id[key] for key in ids if by_id.get(key)]
        for person in data.get("names", []):
            for edge in parsers._dig(person, "knownFor", "edges", default=[]):
                card = catalog_card(parsers._dig(edge, "node", "title"))
                if card:
                    works.append(card)
    if not cards and not people:
        constraints = {
            "titleTextConstraint": {"searchTerm": query},
            "titleTypeConstraint": {"anyTitleTypeIds": sorted(CATALOG_TYPES)},
        }
        data = fetch.fetch_graphql(CATALOG_FIELDS + """
            query CatalogSearch($constraints: AdvancedTitleSearchConstraints!) {
              advancedTitleSearch(first: 50, constraints: $constraints) {
                edges { node { title { ...CatalogCard } } }
              }
            }""", {"constraints": constraints}, country=country)
        cards = [catalog_card(edge["node"]["title"]) for edge in data["advancedTitleSearch"]["edges"]]
    matches_found = [card for card in cards if card and matches(card)]
    matches_found.sort(key=lambda card: card["title"].casefold() != query.casefold())
    return {"results": matches_found, "people": people, "known_for": works}


@app.get("/nutv/search")
def search_catalog():
    query, error = routes.required("query")
    if error:
        return error
    return routes.call("nutv/search", lambda: catalog_search(query, routes.q("country")))
