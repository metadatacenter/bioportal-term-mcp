"""
MCP server for resolving BioPortal ontologies and classes into canonical
(IRI, acronym, name, ...) tuples.

Four tools across two resource types and two access modes:

                          known-identifier            free-text search
  ontology                get_ontology                find_ontology
  class                   get_class                   find_class

The server has no knowledge of any downstream consumer. Each tool returns a typed tuple
identifying the requested resource; consumers map those tuples into their own domain
models.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
import copy
from collections import OrderedDict
from collections.abc import Mapping
from importlib.metadata import PackageNotFoundError, version

import httpx
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field

BIOPORTAL_BASE_URL = "https://data.bioontology.org"
# How long one connect, read or write may take.
HTTP_TIMEOUT_SECONDS = 30.0
# How long a whole lookup may take, redirects and the body included. A server that sends its
# answer a byte at a time would otherwise hold a tool call open indefinitely, since each byte
# resets the read timeout.
HTTP_DEADLINE_SECONDS = 60.0
# The largest answer read. The full ontology catalog is a few megabytes, so this leaves a wide
# margin while keeping a runaway answer from exhausting memory.
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
# How many redirects within BioPortal's own origin a lookup follows.
MAX_REDIRECTS = 5

_REDACTED = "[REDACTED]"

# In-memory TTL cache for successful GET responses (decoded JSON payloads). BioPortal's ontology
# catalog (`/ontologies`) is several megabytes and rarely changes within a session, and repeated
# `get_class` calls against the same ontology re-read `/ontologies/{acronym}` on every call.
CACHE_TTL_SECONDS = 300.0
CACHE_MAX_ENTRIES = 256
_CacheKey = tuple[str, tuple[tuple[str, str], ...]]
_response_cache: OrderedDict[_CacheKey, tuple[float, object]] = OrderedDict()


def clear_cache() -> None:
    """Clears the in-memory BioPortal response cache."""
    _response_cache.clear()


def _cache_key(path: str, params: dict[str, str] | None) -> _CacheKey:
    return (path, tuple(sorted((params or {}).items())))


def _cache_get(key: _CacheKey) -> tuple[bool, object]:
    entry = _response_cache.get(key)
    if entry is None:
        return (False, None)
    expires_at, payload = entry
    if time.monotonic() >= expires_at:
        _response_cache.pop(key, None)
        return (False, None)
    _response_cache.move_to_end(key)
    return (True, copy.deepcopy(payload))


def _cache_put(key: _CacheKey, payload: object) -> None:
    if CACHE_TTL_SECONDS <= 0 or CACHE_MAX_ENTRIES <= 0:
        return
    now = time.monotonic()
    # Evict expired entries first, then oldest entries if at capacity.
    expired = [k for k, (exp, _) in _response_cache.items() if now >= exp]
    for k in expired:
        _response_cache.pop(k, None)
    _response_cache[key] = (now + CACHE_TTL_SECONDS, copy.deepcopy(payload))
    _response_cache.move_to_end(key)
    while len(_response_cache) > CACHE_MAX_ENTRIES:
        _response_cache.popitem(last=False)



def _api_key() -> str:
    """Reads the BioPortal API key from BIOPORTAL_API_KEY. Raises if absent or unusable.

    A key holding anything but visible ASCII, such as a line break pasted into the environment,
    is refused here: the HTTP library would otherwise refuse the header with the whole key in its
    message, and that message would reach the caller.
    """
    key = os.environ.get("BIOPORTAL_API_KEY", "").strip()
    if not key:
        raise RuntimeError(
            "BIOPORTAL_API_KEY env var is not set. "
            "Get a free key at https://bioportal.bioontology.org/account "
            "and export BIOPORTAL_API_KEY=<your-key> before launching the MCP."
        )
    if not all("!" <= c <= "~" for c in key):
        raise RuntimeError(
            "BIOPORTAL_API_KEY contains a character an HTTP header cannot carry, such as a space "
            "or a line break. Correct it, then restart the MCP."
        )
    return key


def _redact(text: str, key: str) -> str:
    """The text with every occurrence of the API key replaced."""
    return text.replace(key, _REDACTED) if key else text


def _same_origin(url: httpx.URL, base: httpx.URL) -> bool:
    """Whether `url` has the scheme, host and port of `base`."""
    return (url.scheme, url.host, url.port) == (base.scheme, base.host, base.port)


def _read_bounded(response: httpx.Response, deadline: float) -> bytes:
    """The body of a streamed response, refused once it passes the size limit or the deadline.

    A body that declares a length over the limit is refused before a byte of it is read.
    """
    declared = response.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_RESPONSE_BYTES:
        raise ValueError(
            f"BioPortal's answer exceeds the {MAX_RESPONSE_BYTES}-byte limit and was not read."
        )
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_bytes():
        total += len(chunk)
        if total > MAX_RESPONSE_BYTES:
            raise ValueError(
                f"BioPortal's answer exceeds the {MAX_RESPONSE_BYTES}-byte limit and was not read."
            )
        if time.monotonic() > deadline:
            raise TimeoutError(
                f"BioPortal did not finish answering within {HTTP_DEADLINE_SECONDS:g} seconds."
            )
        chunks.append(chunk)
    return b"".join(chunks)


# A JSON object as BioPortal returns it. Its values are read through the guards below, which
# check each value's shape before use.
JsonObject = Mapping[str, object]


def _bioportal_get(path: str, params: dict[str, str] | None = None) -> object:
    """Authenticated GET against the BioPortal REST API, returning the decoded JSON body.

    `path` is built by the tools from validated parts; `params` are encoded by httpx. Follows
    redirects within BioPortal's own origin, so a benign restructure on the BioPortal side
    doesn't surface as a tool error, and refuses one that leaves it, so the key never travels to
    another host. The whole exchange must finish within HTTP_DEADLINE_SECONDS and the body must
    fit MAX_RESPONSE_BYTES. Raises httpx.HTTPStatusError on non-2xx final responses; FastMCP
    turns those into structured tool errors the LLM can read. No error carries the key.
    """
    key = _api_key()
    headers = {"Authorization": f"apikey token={key}", "Accept": "application/json"}
    base = httpx.URL(BIOPORTAL_BASE_URL)
    url = httpx.URL(f"{BIOPORTAL_BASE_URL}{path}")
    if not _same_origin(url, base):
        raise ValueError(f"The request path {path!r} leaves BioPortal.")
    cache_key = _cache_key(path, params)
    hit, cached = _cache_get(cache_key)
    if hit:
        return cached
    request_params: dict[str, str] = params or {}
    deadline = time.monotonic() + HTTP_DEADLINE_SECONDS
    try:
        with httpx.Client(timeout=HTTP_TIMEOUT_SECONDS, follow_redirects=False) as client:
            for _ in range(MAX_REDIRECTS + 1):
                with client.stream("GET", url, headers=headers, params=request_params) as response:
                    if response.is_redirect:
                        target = url.join(response.headers.get("location", ""))
                        if not _same_origin(target, base):
                            raise RuntimeError(
                                f"BioPortal redirected {path} to another origin "
                                f"({target.scheme}://{target.host}); the redirect was not followed."
                            )
                        url = target
                        request_params = {}
                        continue
                    response.raise_for_status()
                    body = _read_bounded(response, deadline)
                    break
                if time.monotonic() > deadline:
                    raise TimeoutError(
                        f"BioPortal did not finish answering within {HTTP_DEADLINE_SECONDS:g} seconds."
                    )
            else:
                raise RuntimeError(f"BioPortal redirected {path} more than {MAX_REDIRECTS} times.")
    except httpx.HTTPStatusError as e:
        if key not in str(e):
            raise
        raise httpx.HTTPStatusError(
            _redact(str(e), key), request=e.request, response=e.response
        ) from None
    except httpx.HTTPError as e:
        raise RuntimeError(f"BioPortal request failed: {_redact(str(e), key)}") from None
    try:
        decoded = json.loads(body)
    except (ValueError, RecursionError):
        raise ValueError(f"BioPortal's answer to {path} is not valid JSON.") from None
    _cache_put(cache_key, decoded)
    return decoded


def _bioportal_get_object(path: str, params: dict[str, str] | None = None) -> JsonObject:
    """GET a BioPortal endpoint that answers with a JSON object, as most do."""
    payload = _bioportal_get(path, params)
    if not isinstance(payload, dict):
        raise ValueError(
            f"BioPortal answered {path} with a JSON {type(payload).__name__}; expected an object."
        )
    return payload


def _bioportal_get_array(path: str, params: dict[str, str] | None = None) -> list[object]:
    """GET a BioPortal endpoint that answers with a JSON array, such as `/ontologies`."""
    payload = _bioportal_get(path, params)
    if not isinstance(payload, list):
        raise ValueError(
            f"BioPortal answered {path} with a JSON {type(payload).__name__}; expected an array."
        )
    return payload


def _optional_string(obj: JsonObject, key: str) -> str | None:
    """The value at `key` when it is a non-empty string, otherwise None."""
    value = obj.get(key)
    return value if isinstance(value, str) and value else None


def _required_string(obj: JsonObject, key: str, what: str) -> str:
    """The string at `key`. Raises when it is absent or not a string, naming `what` was read."""
    value = obj.get(key)
    if not isinstance(value, str):
        raise ValueError(f"BioPortal's {what} carries no string '{key}'; got {value!r}.")
    return value


def _nested_object(obj: JsonObject, key: str) -> JsonObject:
    """The object at `key`, or an empty object when it is absent or not an object."""
    value = obj.get(key)
    return value if isinstance(value, dict) else {}


def _objects(items: list[object]) -> list[JsonObject]:
    """The items that are JSON objects."""
    return [item for item in items if isinstance(item, dict)]


def _require_nonblank(value: str, field_name: str) -> str:
    """Strips whitespace and rejects empty values with a clear, LLM-readable message.

    Also rejects a value longer than any identifier or search needs, and one holding a lone
    surrogate, which no request can encode.
    """
    stripped = value.strip() if isinstance(value, str) else ""
    if not stripped:
        raise ValueError(f"{field_name} must be a non-empty string; got {value!r}.")
    if len(stripped) > _MAX_ARGUMENT_LENGTH:
        raise ValueError(
            f"{field_name} is {len(stripped)} characters long; at most "
            f"{_MAX_ARGUMENT_LENGTH} are accepted."
        )
    try:
        stripped.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(f"{field_name} holds a character that cannot be encoded.") from None
    return stripped


# The longest argument accepted. Real IRIs and searches are far shorter.
_MAX_ARGUMENT_LENGTH = 4096

# A BioPortal ontology acronym: letters, digits, '-' and '_'. Every
# acronym in the catalog matches, and nothing that does can step out of its URL path segment.
_ACRONYM = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


def _require_acronym(value: str, field_name: str) -> str:
    """A non-blank acronym that can stand as one URL path segment, stripped of whitespace.

    An acronym is placed in the request path as it is written, so anything else, such as '..',
    '/', '?' or '#', would change which BioPortal endpoint is asked.
    """
    acronym = _require_nonblank(value, field_name)
    if not _ACRONYM.fullmatch(acronym):
        shown = acronym if len(acronym) <= 80 else acronym[:80] + "..."
        raise ValueError(
            f"{field_name} must be a BioPortal acronym of letters, digits, '-' and '_', "
            f"such as 'DOID'; got {shown!r}."
        )
    return acronym


# RFC 3986 scheme syntax: ALPHA *( ALPHA / DIGIT / "+" / "-" / "." )
_IRI_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*")
# Characters disallowed anywhere in an IRI (RFC 3987 §2.2).
_IRI_FORBIDDEN_CHARS = frozenset('<>"{}|\\^`')
# Upper bound for page numbers so pathological values cannot overflow slicing or BioPortal paging.
_MAX_PAGE = 10_000


def _require_iri(value: str, field_name: str) -> str:
    """A non-blank absolute IRI (RFC 3987), stripped of surrounding whitespace.

    Requires a valid scheme (e.g. 'http', 'https', 'urn'), a non-empty authority for hierarchical
    '//' IRIs or a non-empty scheme-specific part otherwise, and refuses whitespace, control
    characters, and characters forbidden in IRIs.
    """
    iri = _require_nonblank(value, field_name)
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in iri):
        raise ValueError(f"{field_name} holds a control character, which no IRI contains.")
    if any(c.isspace() for c in iri):
        raise ValueError(f"{field_name} must be a valid absolute IRI without whitespace; got {iri!r}.")
    if any(c in _IRI_FORBIDDEN_CHARS for c in iri):
        raise ValueError(f"{field_name} holds a character forbidden in IRIs; got {iri!r}.")
    colon = iri.find(":")
    if colon <= 0 or not _IRI_SCHEME.fullmatch(iri[:colon]):
        shown = iri if len(iri) <= 80 else iri[:80] + "..."
        raise ValueError(
            f"{field_name} must be an absolute IRI with a valid scheme (e.g. 'http://...' or 'urn:...'); "
            f"got {shown!r}."
        )
    try:
        parsed = urllib.parse.urlsplit(iri)
    except ValueError as e:
        raise ValueError(f"{field_name} is not a valid IRI: {e}") from None
    rest = iri[colon + 1 :]
    if rest.startswith("//"):
        try:
            hostname = parsed.hostname
        except ValueError as e:
            raise ValueError(f"{field_name} has an invalid authority: {e}") from None
        if not parsed.netloc or not hostname:
            raise ValueError(f"{field_name} must carry a host after '://'; got {iri!r}.")
    else:
        if not parsed.path and not parsed.query and not parsed.fragment:
            raise ValueError(f"{field_name} must carry a scheme-specific identifier after ':'; got {iri!r}.")
    return iri


def _require_page(page: int) -> int:
    """Validates a 1-indexed pagination page number."""
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        raise ValueError(f"page must be a positive integer (1 or greater); got {page!r}.")
    if page > _MAX_PAGE:
        raise ValueError(f"page must be at most {_MAX_PAGE}; got {page!r}.")
    return page


SERVER_NAME = "bioportal-term-mcp"

mcp = FastMCP(SERVER_NAME)


def _server_version() -> str:
    """Reads the installed package version, falling back to "unknown" when the package metadata
    is unavailable (e.g. running from a source tree that was never installed)."""
    try:
        return version(SERVER_NAME)
    except PackageNotFoundError:
        return "unknown"


SERVER_VERSION = _server_version()


# ---------------------------------------------------------------------------
# Tool: ping (diagnostic, no API call)
# ---------------------------------------------------------------------------

@mcp.tool()
def ping(message: str) -> str:
    """Echoes the message back, with the server name and version appended. Used to verify the MCP
    server is reachable and to report which build is running."""
    return f"pong: {message} ({SERVER_NAME} {SERVER_VERSION})"


# ---------------------------------------------------------------------------
# Tool: get_ontology
#
# Maps a known BioPortal acronym (e.g. "DOID") to its canonical (acronym, name,
# ontology_iri) triple.
# ---------------------------------------------------------------------------

class OntologyTuple(BaseModel):
    """Canonical identification of a BioPortal ontology."""

    acronym: str = Field(description="Ontology acronym, e.g. 'DOID'.")
    name: str = Field(description="Human-readable ontology name, e.g. 'Human Disease Ontology'.")
    ontology_iri: str = Field(description="Canonical IRI for the ontology in BioPortal.")


@mcp.tool()
def get_ontology(acronym: str) -> OntologyTuple:
    """Resolves a BioPortal ontology acronym to its canonical (acronym, name, ontology_iri) triple.

    Use this when the caller already knows the acronym (e.g. 'DOID', 'NCIT', 'HRAVS').
    For free-text lookup (e.g. 'Human Disease Ontology' without the acronym), use
    `find_ontology` instead.

    Raises an error if the acronym is empty, unknown, or BioPortal is unreachable.
    """
    acronym = _require_acronym(acronym, "acronym")
    payload = _bioportal_get_object(f"/ontologies/{acronym}")
    return OntologyTuple(
        acronym=_required_string(payload, "acronym", "ontology"),
        name=_required_string(payload, "name", "ontology"),
        ontology_iri=_required_string(payload, "@id", "ontology"),
    )


# ---------------------------------------------------------------------------
# Tool: find_ontology
#
# Free-text search over BioPortal's ontology catalog. Unlike find_class,
# BioPortal has no server-side text-search endpoint for ontologies — the
# /ontologies endpoint returns the full catalog as a flat list, which we
# rank client-side. The cost is one HTTP call per invocation; trivially
# cacheable later if it becomes a hotspot.
# ---------------------------------------------------------------------------


def _rank_ontology_match(tuple_: OntologyTuple, query_lower: str) -> tuple[int, str]:
    """Sort key: more-specific matches sort first.

    Priorities (lowest tuple key wins):
      0: exact acronym match (case-insensitive)
      1: acronym prefix match
      2: name prefix match
      3: substring match in either field
    Within each band, sort alphabetically by acronym for determinism.
    """
    acro = tuple_.acronym.lower()
    name = tuple_.name.lower()
    if acro == query_lower:
        band = 0
    elif acro.startswith(query_lower):
        band = 1
    elif name.startswith(query_lower):
        band = 2
    else:
        band = 3
    return (band, tuple_.acronym.lower())


@mcp.tool()
def find_ontology(query: str, max_results: int = 20, page: int = 1) -> list[OntologyTuple]:
    """Free-text search for BioPortal ontologies, returning a ranked list of candidates.

    Use this when the caller knows part of the ontology's name or acronym but not the
    exact value (e.g. 'human disease', 'cancer', 'NCIT'). For known-acronym lookup, use
    `get_ontology(acronym)` directly.

    Each hit carries the same (acronym, name, ontology_iri) triple `get_ontology` would
    return — no follow-up call is needed.

    Matching is case-insensitive substring over both the acronym and the human-readable
    name. Ranking prefers exact acronym matches, then acronym/name prefix matches, then
    substring hits. `max_results` is capped at 50 client-side; `page` is 1-indexed to
    retrieve subsequent slices of the ranked matches.

    Implementation note: BioPortal's `/ontologies` endpoint returns the full catalog and
    is cached in memory with a TTL; filtering, ranking, and paging happen client-side.
    """
    query = _require_nonblank(query, "query")
    page = _require_page(page)
    query_lower = query.lower()
    capped_max = max(1, min(max_results, _MAX_SEARCH_RESULTS))

    payload = _bioportal_get_array("/ontologies")

    candidates: list[OntologyTuple] = []
    for entry in _objects(payload):
        acronym = _optional_string(entry, "acronym") or ""
        name = _optional_string(entry, "name") or ""
        if not acronym and not name:
            continue
        if query_lower in acronym.lower() or query_lower in name.lower():
            candidates.append(
                OntologyTuple(
                    acronym=acronym,
                    name=name,
                    ontology_iri=_optional_string(entry, "@id") or "",
                )
            )

    candidates.sort(key=lambda t: _rank_ontology_match(t, query_lower))
    start = (page - 1) * capped_max
    return candidates[start : start + capped_max]


# ---------------------------------------------------------------------------
# Tool: get_class
#
# Maps a known class IRI within a known ontology to a canonical identification
# tuple (class_iri, pref_label, label, ontology_acronym, ontology_name).
# ---------------------------------------------------------------------------


class ClassTuple(BaseModel):
    """Canonical identification of a class within a BioPortal ontology."""

    class_iri: str = Field(description="Canonical IRI for the class.")
    pref_label: str = Field(description="skos:prefLabel for the class.")
    label: str = Field(
        description="rdfs:label for the class, or the prefLabel if no separate label exists."
    )
    ontology_acronym: str = Field(description="Acronym of the containing ontology, e.g. 'DOID'.")
    ontology_name: str = Field(
        description="Human-readable name of the containing ontology, e.g. 'Human Disease Ontology'."
    )


def _first_label_string(raw: object) -> str | None:
    """Coerces BioPortal's polymorphic label field into a single string, or None.

    BioPortal returns rdfs:label either as a single string, a list of strings, or
    absent. This normalizes all three cases.
    """
    if isinstance(raw, str) and raw.strip():
        return raw
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, str) and item.strip():
                return item
    return None


@mcp.tool()
def get_class(class_iri: str, ontology_acronym: str) -> ClassTuple:
    """Resolves a class IRI within a BioPortal ontology to its canonical 5-tuple.

    Returns (class_iri, pref_label, label, ontology_acronym, ontology_name). Use this
    when the caller already knows the class IRI (e.g. 'http://purl.obolibrary.org/obo/DOID_4').
    For free-text lookup (e.g. 'Disease in DOID'), use `find_class` instead.

    Two HTTP calls happen: one to the class endpoint, one to the ontology endpoint to
    fetch the ontology's display name. Raises an error if either lookup fails.
    """
    class_iri = _require_iri(class_iri, "class_iri")
    ontology_acronym = _require_acronym(ontology_acronym, "ontology_acronym")

    # BioPortal class endpoint: /ontologies/{acronym}/classes/{double-url-encoded-iri}.
    # `safe=''` forces encoding of `:` and `/` which are normally path delimiters.
    encoded_iri = urllib.parse.quote(class_iri, safe="")
    class_payload = _bioportal_get_object(f"/ontologies/{ontology_acronym}/classes/{encoded_iri}")
    ontology_payload = _bioportal_get_object(f"/ontologies/{ontology_acronym}")

    found_iri = _required_string(class_payload, "@id", "class")
    pref_label = _optional_string(class_payload, "prefLabel") or found_iri
    label = _first_label_string(class_payload.get("label")) or pref_label

    return ClassTuple(
        class_iri=found_iri,
        pref_label=pref_label,
        label=label,
        ontology_acronym=_required_string(ontology_payload, "acronym", "ontology"),
        ontology_name=_required_string(ontology_payload, "name", "ontology"),
    )


# ---------------------------------------------------------------------------
# Tool: find_class
#
# Free-text search for classes across BioPortal, optionally scoped to one
# ontology. Returns a ranked list of candidates rather than a single tuple;
# the orchestrating LLM picks the right one and may follow up with
# get_class() to canonicalize.
# ---------------------------------------------------------------------------


class ClassSearchHit(BaseModel):
    """One candidate result from a class search.

    Lighter than `ClassTuple` because search responses don't always inline the
    full ontology metadata. When `ontology_name` is None, the orchestrating LLM
    can call `get_ontology(ontology_acronym)` to fill it, or call `get_class`
    on the chosen hit to get the full canonical 5-tuple.
    """

    class_iri: str = Field(description="Canonical IRI for the class.")
    pref_label: str = Field(description="skos:prefLabel for the class.")
    label: str = Field(
        description="rdfs:label for the class, or the prefLabel if no separate label exists."
    )
    ontology_acronym: str = Field(description="Acronym of the containing ontology, e.g. 'DOID'.")
    ontology_name: str | None = Field(
        default=None,
        description=(
            "Human-readable ontology name if BioPortal's search inlined it; None otherwise. "
            "Call get_ontology(ontology_acronym) to fill in the None case."
        ),
    )


# Page-size cap. BioPortal's defaults are sane, but we cap client-side too so a
# misbehaving caller can't ask for 10,000 results and dump them into the LLM's context.
_MAX_SEARCH_RESULTS = 50


def _extract_acronym_from_ontology_link(link: str) -> str:
    """Extracts e.g. 'DOID' from 'https://data.bioontology.org/ontologies/DOID'.

    Used as a fallback when a BioPortal search hit doesn't inline the ontology
    metadata. Returns "" if the link doesn't end in an acronym segment.
    """
    if not link:
        return ""
    return link.rstrip("/").rsplit("/", 1)[-1]


def _search_hits(payload: JsonObject) -> list[JsonObject]:
    """The hits of a `/search` answer: the objects in its `collection` array."""
    collection = payload.get("collection")
    return _objects(collection) if isinstance(collection, list) else []


def _hit_ontology_acronym(entry: JsonObject) -> str:
    """The acronym of a search hit's ontology, from the inlined `ontology` object when it has
    one and from the `links.ontology` URL otherwise."""
    return _optional_string(_nested_object(entry, "ontology"), "acronym") or (
        _extract_acronym_from_ontology_link(
            _optional_string(_nested_object(entry, "links"), "ontology") or ""
        )
    )


@mcp.tool()
def find_class(
    query: str,
    ontology_acronym: str | None = None,
    max_results: int = 20,
    page: int = 1,
) -> list[ClassSearchHit]:
    """Free-text search for ontology classes, returning a ranked list of candidates.

    Use this when the caller knows the term name but not the IRI (e.g. 'disease',
    'melanoma'). Optionally scope to a single ontology by passing its acronym
    (e.g. 'DOID', 'NCIT'); without scope, BioPortal searches all ontologies and
    returns the highest-ranking matches across the full corpus.

    The returned list is ordered by BioPortal's relevance score. Each hit carries
    enough information to identify the class (IRI, label, source ontology). For
    the full canonical 5-tuple, follow up with `get_class(hit.class_iri, hit.ontology_acronym)`.

    `max_results` is capped at 50 client-side; values above that are silently
    truncated to avoid flooding the orchestrating LLM's context with low-ranked
    candidates. Pass `page` (1-indexed, default 1) to retrieve subsequent pages
    from BioPortal's `/search` endpoint.
    """
    query = _require_nonblank(query, "query")
    page = _require_page(page)
    capped_max = max(1, min(max_results, _MAX_SEARCH_RESULTS))

    params: dict[str, str] = {"q": query, "pagesize": str(capped_max)}
    if page > 1:
        params["page"] = str(page)
    if ontology_acronym is not None:
        # Only validate when actually provided; absent (None) means "search all ontologies".
        params["ontologies"] = _require_nonblank(ontology_acronym, "ontology_acronym")

    payload = _bioportal_get_object("/search", params=params)

    hits: list[ClassSearchHit] = []
    for entry in _search_hits(payload):
        # BioPortal sometimes inlines ontology metadata as an `ontology` object;
        # sometimes only as a `links.ontology` URL. Handle both.
        ontology_meta = _nested_object(entry, "ontology")
        acronym = _hit_ontology_acronym(entry)

        class_iri = _required_string(entry, "@id", "search hit")
        pref_label = _optional_string(entry, "prefLabel") or class_iri
        label = _first_label_string(entry.get("label")) or pref_label

        hits.append(
            ClassSearchHit(
                class_iri=class_iri,
                pref_label=pref_label,
                label=label,
                ontology_acronym=acronym,
                ontology_name=_optional_string(ontology_meta, "name"),
            )
        )

    return hits


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    """Entry point referenced by the `bioportal-term-mcp` console script in pyproject.toml."""
    mcp.run()


if __name__ == "__main__":
    main()
