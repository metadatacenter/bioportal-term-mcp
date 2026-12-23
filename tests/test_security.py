"""
Adversarial tests for the tools and their BioPortal client.

The arguments come from a language model, which may be steered by whatever text it has read, so
each test assumes a hostile argument: an acronym or IRI that tries to reach another BioPortal
endpoint, a search that tries to add query parameters, and values of the wrong type, size or
encoding. BioPortal's answers are treated the same way: a redirect to another host, an answer too
large or too slow to read, and a body that is not the JSON it should be. Throughout, the API key
must never appear in what a caller or a log sees.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest
import respx
from httpx import Response
from mcp.server.fastmcp.exceptions import ToolError

from bioportal_term_mcp import server
from bioportal_term_mcp.server import (
    _require_acronym,
    _require_iri,
    find_class,
    find_ontology,
    find_value_set,
    get_class,
    get_ontology,
    get_value_set,
)

KEY = "0123abcd-4567-89ef-0123-456789abcdef"
BASE = "https://data.bioontology.org"
FIXTURES = Path(__file__).parent / "fixtures" / "bioportal"


@pytest.fixture
def api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BIOPORTAL_API_KEY", KEY)


@pytest.fixture
def no_network() -> Iterator[None]:
    """Fails the test if any request is sent."""
    with respx.mock(assert_all_called=False) as router:
        any_request = router.route().mock(return_value=Response(500))
        yield
        assert not any_request.called, f"a request was sent: {any_request.calls.last.request.url}"


# ---------------------------------------------------------------------------
# Acronyms placed in the request path
# ---------------------------------------------------------------------------

HOSTILE_ACRONYMS = [
    "..",
    ".",
    "../users",
    "../../users",
    "DOID/../../users",
    "DOID/..",
    "./DOID",
    "DOID/classes/x",
    "DOID?include=all",
    "DOID?apikey=attacker",
    "DOID&apikey=attacker",
    "DOID#fragment",
    "DOID;jsessionid=x",
    "%2e%2e",
    "%2E%2E%2Fusers",
    "DOID%2F..%2F..%2Fusers",
    "DOID\\..\\users",
    "DOID\r\nX-Injected: 1",
    "DOID\x00",
    "DOID\tX",
    "DO ID",
    "@evil.example",
    "evil.example@",
    "http://evil.example/",
    "//evil.example",
    "-DOID",
    "_DOID",
    "D" * 65,
    "DO\u0130D",
    "\uff24\uff2f\uff29\uff24",
    "DOID\u202e",
]


def _acronym_calls(acronym: str):
    yield lambda: get_ontology(acronym)
    yield lambda: get_class("http://purl.obolibrary.org/obo/DOID_4", acronym)
    yield lambda: get_value_set("http://example.org/vs/1", acronym)


@pytest.mark.usefixtures("api_key", "no_network")
@pytest.mark.parametrize("acronym", HOSTILE_ACRONYMS)
def test_an_acronym_that_could_leave_its_path_segment_is_refused_before_any_request(acronym: str):
    for call in _acronym_calls(acronym):
        with pytest.raises(ValueError, match="must be a BioPortal acronym"):
            call()


def test_every_acronym_in_the_recorded_catalog_is_accepted():
    recorded = json.loads((FIXTURES / "ontologies.json").read_text())["response"]["body"]
    acronyms = [entry["acronym"] for entry in recorded if isinstance(entry, dict) and entry.get("acronym")]
    assert len(acronyms) > 1000
    for acronym in acronyms:
        assert _require_acronym(acronym, "acronym") == acronym
    assert _require_acronym("  DOID  ", "acronym") == "DOID"


def test_a_refused_acronym_is_shown_truncated():
    with pytest.raises(ValueError) as refused:
        _require_acronym("../" * 2000, "acronym")
    assert len(str(refused.value)) < 300


# ---------------------------------------------------------------------------
# IRIs placed in the request path
# ---------------------------------------------------------------------------

SMUGGLING_IRIS = [
    "http://purl.obolibrary.org/obo/DOID_4",
    "../../users",
    "../users?apikey=x",
    "a/../../../users",
    "http://example.org/a?b=c&d=e#f",
    "http://evil.example/@x",
    "%2e%2e",
    "%2e%2e%2f%2e%2e%2fusers",
    "..%2fusers",
    "...",
    "http://example.org/caf\u00e9",
    "urn:x:\u202e",
]


@pytest.mark.usefixtures("api_key")
@pytest.mark.parametrize("iri", SMUGGLING_IRIS)
def test_an_iri_stays_one_percent_encoded_path_segment(iri: str):
    with respx.mock(assert_all_called=False) as router:
        route = router.route().mock(
            return_value=Response(200, json={"@id": iri, "prefLabel": "x", "acronym": "DOID", "name": "D"})
        )
        get_class(iri, "DOID")
        get_value_set(iri, "HRAVS")
    for call in route.calls:
        url = call.request.url
        assert url.host == "data.bioontology.org"
        assert url.query == b""
        assert url.fragment == ""
        segments = url.raw_path.decode().split("/")
        assert "." not in segments and ".." not in segments, url
        if "/classes/" in url.raw_path.decode():
            assert segments[:2] == ["", "ontologies"] and segments[3] == "classes" and len(segments) == 5, url
            assert unquote(segments[4]) == iri


@pytest.mark.usefixtures("api_key", "no_network")
@pytest.mark.parametrize("iri", [".", "..", " .. ", "http://x.org/\r\nX: y", "x\x00", "x\x7f", "x\x1b[31m"])
def test_an_iri_no_path_can_carry_is_refused_before_any_request(iri: str):
    with pytest.raises(ValueError):
        get_class(iri, "DOID")
    with pytest.raises(ValueError):
        get_value_set(iri, "HRAVS")


def test_an_iri_check_keeps_ordinary_iris():
    for iri in ["http://purl.obolibrary.org/obo/DOID_4", "urn:uuid:1", "https://x.org/a?b#c", "..."]:
        assert _require_iri(iri, "class_iri") == iri


# ---------------------------------------------------------------------------
# Search arguments placed in the query string
# ---------------------------------------------------------------------------

SMUGGLING_QUERIES = [
    "melanoma&apikey=attacker",
    "melanoma&ontologies=EVIL&pagesize=10000",
    "melanoma#fragment",
    "melanoma?x=1",
    "melanoma\r\nX-Injected: 1",
    "melanoma\x00",
    "%26apikey%3Dattacker",
    "../../users",
]


@pytest.mark.usefixtures("api_key")
@pytest.mark.parametrize("query", SMUGGLING_QUERIES)
def test_a_search_argument_stays_one_query_parameter(query: str):
    with respx.mock(assert_all_called=False) as router:
        route = router.get(f"{BASE}/search").mock(return_value=Response(200, json={"collection": []}))
        find_class(query, max_results=5)
        find_class(query, ontology_acronym=query.strip() + "X", max_results=5)
        find_value_set(query, query.strip() + "X", max_results=5)
    assert route.call_count == 3
    expected_ontologies = [None, query.strip() + "X", query.strip() + "X"]
    for call, ontologies in zip(route.calls, expected_ontologies):
        url = call.request.url
        assert url.host == "data.bioontology.org"
        assert url.path == "/search"
        params = dict(url.params.multi_items())
        assert params.pop("q") == query.strip()
        assert params.pop("pagesize") == "5"
        assert params.pop("ontologies", None) == ontologies
        assert params == {}, f"extra parameters were smuggled in: {params}"
        assert len(url.params.multi_items()) == (2 if ontologies is None else 3)


@pytest.mark.usefixtures("api_key", "no_network")
@pytest.mark.parametrize(
    "call",
    [
        lambda: find_class("x" * 5000),
        lambda: find_ontology("x" * 5000),
        lambda: find_value_set("x" * 5000, "HRAVS"),
        lambda: get_class("http://x.org/" + "a" * 5000, "DOID"),
        lambda: find_class("\ud800"),
        lambda: get_class("http://x.org/\udfff", "DOID"),
    ],
)
def test_an_oversized_or_unencodable_argument_is_refused_before_any_request(call):
    with pytest.raises(ValueError):
        call()


# ---------------------------------------------------------------------------
# The API key
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("no_network")
@pytest.mark.parametrize("bad_key", [KEY + "\nX-Injected: 1", KEY[:8] + "\r\n" + KEY[8:], "abc def", KEY + "\x07", KEY + "\u00e9"])
def test_a_key_no_header_can_carry_is_refused_without_echoing_it(monkeypatch: pytest.MonkeyPatch, bad_key: str):
    monkeypatch.setenv("BIOPORTAL_API_KEY", bad_key)
    with pytest.raises(RuntimeError, match="BIOPORTAL_API_KEY contains a character") as refused:
        get_ontology("DOID")
    assert KEY not in str(refused.value) and "abc def" not in str(refused.value)


@pytest.mark.usefixtures("api_key")
def test_a_transport_failure_naming_the_key_is_redacted_and_unchained():
    with respx.mock(assert_all_called=False) as router:
        router.route().mock(side_effect=httpx.ConnectError(f"refused while sending apikey token={KEY}"))
        with pytest.raises(RuntimeError) as failed:
            get_ontology("DOID")
    assert KEY not in str(failed.value)
    assert "[REDACTED]" in str(failed.value)
    assert failed.value.__cause__ is None and failed.value.__suppress_context__


@pytest.mark.usefixtures("api_key")
@pytest.mark.parametrize("status", [400, 401, 403, 404, 500, 503])
def test_an_error_status_never_carries_the_key(status: int):
    with respx.mock(assert_all_called=False) as router:
        router.route().mock(return_value=Response(status, text=f"echo: apikey token={KEY}"))
        with pytest.raises(httpx.HTTPStatusError) as failed:
            get_ontology("DOID")
    assert KEY not in str(failed.value)


@pytest.mark.usefixtures("api_key")
def test_the_key_travels_only_in_the_authorization_header():
    with respx.mock(assert_all_called=False) as router:
        route = router.route().mock(return_value=Response(200, json={"collection": []}))
        find_class("melanoma")
    request = route.calls.last.request
    assert request.headers["Authorization"] == f"apikey token={KEY}"
    assert KEY not in str(request.url)


# ---------------------------------------------------------------------------
# Redirects
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("api_key")
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize(
    "location",
    [
        "https://evil.example/steal",
        "http://data.bioontology.org/ontologies/DOID",
        "https://data.bioontology.org:8443/ontologies/DOID",
        "//evil.example/steal",
        "https://data.bioontology.org.evil.example/x",
        "https://user@evil.example/x",
    ],
)
def test_a_redirect_to_another_origin_is_not_followed(status: int, location: str):
    with respx.mock(assert_all_called=False) as router:
        origin = router.get(f"{BASE}/ontologies/DOID").mock(
            return_value=Response(status, headers={"Location": location})
        )
        elsewhere = router.route().mock(return_value=Response(200, json={"acronym": "X", "name": "X", "@id": "X"}))
        with pytest.raises(RuntimeError, match="redirect was not followed"):
            get_ontology("DOID")
    assert origin.call_count == 1
    assert not elsewhere.called, f"followed to {elsewhere.calls.last.request.url}"


@pytest.mark.usefixtures("api_key")
def test_a_redirect_within_bioportal_is_followed_with_the_key():
    body = {"acronym": "DOID", "name": "Human Disease Ontology", "@id": f"{BASE}/ontologies/DOID"}
    with respx.mock(assert_all_called=True) as router:
        router.get(f"{BASE}/ontologies/OLD").mock(
            return_value=Response(301, headers={"Location": "/ontologies/DOID"})
        )
        moved = router.get(f"{BASE}/ontologies/DOID").mock(return_value=Response(200, json=body))
        assert get_ontology("OLD").acronym == "DOID"
    assert moved.calls.last.request.headers["Authorization"] == f"apikey token={KEY}"


@pytest.mark.usefixtures("api_key")
def test_a_redirect_loop_is_cut_off():
    with respx.mock(assert_all_called=False) as router:
        loop = router.get(f"{BASE}/ontologies/DOID").mock(
            return_value=Response(302, headers={"Location": "/ontologies/DOID"})
        )
        with pytest.raises(RuntimeError, match="more than 5 times"):
            get_ontology("DOID")
    assert loop.call_count == server.MAX_REDIRECTS + 1


# ---------------------------------------------------------------------------
# Answer size, time and shape
# ---------------------------------------------------------------------------


@pytest.fixture
def small_limit(monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(server, "MAX_RESPONSE_BYTES", 1024)
    return 1024


@pytest.mark.usefixtures("api_key")
def test_an_answer_declaring_more_than_the_limit_is_refused(small_limit: int):
    with respx.mock(assert_all_called=False) as router:
        router.route().mock(return_value=Response(200, content=b" " * (small_limit + 1)))
        with pytest.raises(ValueError, match="exceeds the 1024-byte limit"):
            find_ontology("x")


@pytest.mark.usefixtures("api_key")
def test_a_streamed_answer_past_the_limit_is_abandoned(small_limit: int):
    sent: list[int] = []

    def endless() -> Iterator[bytes]:
        for _ in range(10_000):
            sent.append(1)
            yield b"[" * 256

    with respx.mock(assert_all_called=False) as router:
        router.route().mock(return_value=Response(200, content=endless()))
        with pytest.raises(ValueError, match="exceeds the 1024-byte limit"):
            find_ontology("x")
    assert len(sent) < 100, "the answer was read well past the limit"


@pytest.mark.usefixtures("api_key")
def test_a_compressed_answer_is_measured_after_decompression(small_limit: int):
    bomb = gzip.compress(b"[" + b" " * 1_000_000 + b"]")
    assert len(bomb) < small_limit * 2
    with respx.mock(assert_all_called=False) as router:
        router.route().mock(return_value=Response(200, content=bomb, headers={"Content-Encoding": "gzip"}))
        with pytest.raises(ValueError, match="exceeds the 1024-byte limit"):
            find_ontology("x")


@pytest.mark.usefixtures("api_key")
def test_an_answer_that_drips_is_abandoned_at_the_deadline(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(server, "HTTP_DEADLINE_SECONDS", 0.5)

    def drip() -> Iterator[bytes]:
        yield b"["
        for _ in range(100):
            time.sleep(0.05)
            yield b" "
        yield b"]"

    started = time.monotonic()
    with respx.mock(assert_all_called=False) as router:
        router.route().mock(return_value=Response(200, content=drip()))
        with pytest.raises(TimeoutError, match="within 0.5 seconds"):
            find_ontology("x")
    assert time.monotonic() - started < 2


@pytest.mark.usefixtures("api_key")
@pytest.mark.parametrize(
    "body",
    [
        b"[" * 1_000_000 + b"]" * 1_000_000,
        b'{"a":' * 1_000_000 + b"1" + b"}" * 1_000_000,
        b"\xff\xfe\x00garbage",
        b"<html>not json</html>",
        b"",
        b"1" * 10_000,
        b'{"acronym": "DOID", "name": "D", "@id": "x"',
    ],
)
def test_a_body_that_is_not_json_is_a_clean_error(body: bytes):
    with respx.mock(assert_all_called=False) as router:
        router.route().mock(return_value=Response(200, content=body))
        with pytest.raises(ValueError, match="is not valid JSON"):
            get_ontology("DOID")


@pytest.mark.usefixtures("api_key")
def test_a_deeply_nested_body_through_the_tool_call_path_is_a_tool_error():
    with respx.mock(assert_all_called=False) as router:
        router.route().mock(return_value=Response(200, content=b"[" * 1_000_000 + b"]" * 1_000_000))
        with pytest.raises(ToolError, match="is not valid JSON") as failed:
            _call("get_ontology", {"acronym": "DOID"})
    _assert_clean(failed.value)


@pytest.mark.usefixtures("api_key")
@pytest.mark.parametrize(
    "payload",
    [
        [],
        "a string",
        None,
        {"acronym": ["DOID"], "name": {"x": 1}, "@id": 7},
        {"collection": "not a list"},
        {"collection": [None, 1, "x", [], {"@id": 5}]},
    ],
)
def test_an_answer_of_the_wrong_shape_is_a_clean_error_or_skipped(payload: object):
    with respx.mock(assert_all_called=False) as router:
        router.route().mock(return_value=Response(200, json=payload))
        for call in (lambda: get_ontology("DOID"), lambda: find_class("x"), lambda: find_ontology("x")):
            try:
                call()
            except ValueError:
                pass


# ---------------------------------------------------------------------------
# Arguments of every shape, through FastMCP as a client sends them
# ---------------------------------------------------------------------------

VALID_ARGUMENTS = {
    "ping": {"message": "hello"},
    "get_ontology": {"acronym": "DOID"},
    "find_ontology": {"query": "disease", "max_results": 5},
    "get_class": {"class_iri": "http://purl.obolibrary.org/obo/DOID_4", "ontology_acronym": "DOID"},
    "find_class": {"query": "melanoma", "ontology_acronym": "DOID", "max_results": 5},
    "get_value_set": {"value_set_iri": "http://example.org/vs/1", "vs_collection": "HRAVS"},
    "find_value_set": {"query": "unit", "vs_collection": "HRAVS", "max_results": 5},
}

HOSTILE_VALUES: list[object] = [
    None,
    42,
    -(10**400),
    1.5,
    float("inf"),
    True,
    [],
    ["DOID"],
    {"$ne": None},
    {"a": {"b": {"c": [1, [2, [3]]]}}},
    "",
    " ",
    "\x00",
    "\ud800",
    "x" * 1_000_000,
    "../../users",
    "DOID?apikey=x",
]


def _call(name: str, arguments: Mapping[str, object]) -> object:
    return asyncio.run(server.mcp.call_tool(name, dict(arguments)))


def _assert_clean(error: BaseException) -> None:
    text = str(error)
    assert "Traceback" not in text and 'File "' not in text, text[:500]
    assert KEY not in text


@pytest.mark.usefixtures("api_key")
@pytest.mark.parametrize("name", sorted(VALID_ARGUMENTS))
def test_every_tool_answers_every_argument_shape_with_a_result_or_a_tool_error(name: str):
    with respx.mock(assert_all_called=False) as router:
        router.route().mock(return_value=Response(404, text="not found"))
        for arguments in ({}, {"unexpected": 1}):
            try:
                _call(name, arguments)
            except ToolError as error:
                _assert_clean(error)
        for parameter in VALID_ARGUMENTS[name]:
            for value in HOSTILE_VALUES:
                arguments = dict(VALID_ARGUMENTS[name])
                arguments[parameter] = value
                try:
                    _call(name, arguments)
                except ToolError as error:
                    _assert_clean(error)


@pytest.mark.usefixtures("api_key", "no_network")
@pytest.mark.parametrize(
    ("name", "parameter"),
    [
        ("get_ontology", "acronym"),
        ("get_class", "ontology_acronym"),
        ("get_class", "class_iri"),
        ("get_value_set", "vs_collection"),
        ("get_value_set", "value_set_iri"),
    ],
)
@pytest.mark.parametrize("value", [None, 42, ["DOID"], {"a": 1}, "", "..", "x\r\ny"])
def test_a_path_argument_of_the_wrong_shape_is_a_tool_error_before_any_request(
    name: str, parameter: str, value: object
):
    arguments = dict(VALID_ARGUMENTS[name])
    arguments[parameter] = value
    with pytest.raises(ToolError) as refused:
        _call(name, arguments)
    _assert_clean(refused.value)


# ---------------------------------------------------------------------------
# The server over stdio
# ---------------------------------------------------------------------------


def test_the_server_answers_hostile_calls_over_stdio_and_keeps_serving():
    """Starts the server as a client would and sends it hostile calls. No key is set and the
    hostile arguments are refused before any request, so nothing leaves the machine."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    environment = {k: v for k, v in os.environ.items() if k != "BIOPORTAL_API_KEY"}
    parameters = StdioServerParameters(
        command=sys.executable, args=["-m", "bioportal_term_mcp"], env=environment
    )
    hostile_calls: list[tuple[str, dict[str, object]]] = [
        ("get_ontology", {"acronym": "../users"}),
        ("get_ontology", {"acronym": "DOID?include=all"}),
        ("get_ontology", {"acronym": 42}),
        ("get_ontology", {}),
        ("get_class", {"class_iri": "..", "ontology_acronym": "DOID"}),
        ("get_class", {"class_iri": {"nested": [1, 2]}, "ontology_acronym": "DOID"}),
        ("find_class", {"query": "x" * 100_000}),
        ("find_ontology", {"query": "x", "max_results": "lots"}),
        ("no_such_tool", {}),
    ]

    async def session() -> None:
        async with stdio_client(parameters) as (read, write):
            async with ClientSession(read, write) as client:
                await client.initialize()
                for name, arguments in hostile_calls:
                    result = await client.call_tool(name, arguments)
                    assert result.isError, f"{name} {str(arguments)[:80]} was not refused: {result}"
                    text = " ".join(getattr(item, "text", "") for item in result.content)
                    assert "Traceback" not in text, text[:500]
                pinged = await client.call_tool("ping", {"message": "still here"})
                assert not pinged.isError
                assert getattr(pinged.content[0], "text", "").startswith("pong: still here")

    asyncio.run(asyncio.wait_for(session(), timeout=60))


def test_the_module_runs_from_this_interpreter():
    """The stdio test launches `python -m bioportal_term_mcp` with this interpreter."""
    completed = subprocess.run(
        [sys.executable, "-c", "import bioportal_term_mcp.server"], capture_output=True, timeout=60
    )
    assert completed.returncode == 0, completed.stderr.decode()
