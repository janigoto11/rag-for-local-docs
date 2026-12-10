"""MCP-palvelimen virhetilanteet: mitä agentti saa tietää, kun taustapalvelu ei toimi.

Työkaluja kutsutaan MCP-palvelimen kautta kuten agentti tekisi. Näin testit varmistavat,
että viesti välittyy agentille asti eikä muutu SDK:n yleiseksi "Error executing tool"
-virheeksi.
"""

import asyncio

import pytest
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

from localrag import mcp_server
from localrag.config import Settings
from localrag.embeddings import OllamaEmbedder
from localrag.indexer import index_root
from localrag.reranking import RerankerUnavailableError

# Portti 1 ei vastaa, joten yhteys hylätään heti.
UNREACHABLE_DB = "postgresql://localrag:localrag@127.0.0.1:1/localrag_test"
UNREACHABLE_OLLAMA = "http://127.0.0.1:1"


@pytest.fixture
def server(monkeypatch):
    """Nollaa MCP-palvelimen tilan; palauttaa funktion, jolla asetukset ja embedder vaihdetaan."""
    current: dict = {}
    monkeypatch.setattr(mcp_server, "_conn", None)
    monkeypatch.setattr(mcp_server, "_embedder", None)
    monkeypatch.setattr(mcp_server, "get_settings", lambda: current["settings"])

    def use(settings: Settings, embedder=None) -> None:
        current["settings"] = settings
        mcp_server._embedder = embedder

    yield use
    mcp_server._drop_connection()


def call(tool: str, **arguments):
    return asyncio.run(mcp_server.mcp.call_tool(tool, arguments))


def assert_reported_to_agent(exc: pytest.ExceptionInfo, *phrases: str) -> None:
    assert not isinstance(exc.value, UnexpectedToolError), "syy ei välity agentille"
    message = str(exc.value)
    for phrase in phrases:
        assert phrase in message, f"{phrase!r} puuttuu viestistä: {message}"


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("search_documents", {"query": "salasana"}),
        ("list_documents", {}),
        ("read_document", {"path": "/tmp/x.md"}),
    ],
)
def test_database_down_is_reported_to_agent(server, caplog, tool, arguments):
    server(Settings(_env_file=None, database_url=UNREACHABLE_DB))

    with pytest.raises(ToolError) as exc:
        call(tool, **arguments)

    assert_reported_to_agent(
        exc, "tietokantaan ei saada yhteyttä", "eikä käyttäjä voi korjata", "äläkä vastaa"
    )
    # Ylläpitäjälle lokiin tekninen syy ja korjausohje
    assert "scripts/services.sh start" in caplog.text


@pytest.mark.integration
def test_embedding_service_down_is_reported_to_agent(env, server, caplog):
    settings, _, _, _ = env
    broken = settings.model_copy(update={"ollama_url": UNREACHABLE_OLLAMA})
    server(broken, OllamaEmbedder(broken))

    with pytest.raises(ToolError) as exc:
        call("search_documents", query="salasana")

    assert_reported_to_agent(exc, "kielimallipalvelu ei vastaa", "eikä käyttäjä voi korjata")
    assert "Embedding-palvelu" in caplog.text
    # Tietokanta toimii, joten listaus onnistuu silti
    assert call("list_documents") is not None


@pytest.mark.integration
def test_search_recovers_when_database_comes_back(env, server):
    settings, conn, embedder, docs = env
    index_root(conn, docs, settings, embedder)

    server(settings.model_copy(update={"database_url": UNREACHABLE_DB}), embedder)
    with pytest.raises(ToolError):
        call("search_documents", query="salasana")

    server(settings, embedder)  # kanta "käynnistyy"
    hits = mcp_server.search_documents("USB-muistitikkujen käyttö", limit=3)
    assert hits[0]["path"].endswith("tietoturvaohje.pdf")


@pytest.mark.integration
def test_search_works_without_reranker_when_it_is_unavailable(env, server, monkeypatch):
    settings, conn, embedder, docs = env
    index_root(conn, docs, settings, embedder)
    server(settings, embedder)

    def unavailable(_settings):
        raise RerankerUnavailableError("mallin lataus epäonnistui")

    monkeypatch.setattr(mcp_server, "get_reranker", unavailable)
    hits = mcp_server.search_documents("USB-muistitikkujen käyttö", limit=3)
    assert hits[0]["path"].endswith("tietoturvaohje.pdf")


@pytest.mark.integration
def test_deleted_file_is_reported_to_agent(env, server):
    settings, conn, embedder, docs = env
    index_root(conn, docs, settings, embedder)
    server(settings, embedder)
    deleted = docs / "perehdytys-ukk.txt"
    deleted.unlink()  # poistettu levyltä, mutta indeksiä ei ole päivitetty

    with pytest.raises(ToolError) as exc:
        call("read_document", path=str(deleted))

    assert_reported_to_agent(exc, "ei enää löydy levyltä")
