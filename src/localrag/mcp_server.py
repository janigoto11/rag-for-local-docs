"""MCP-palvelin, joka tarjoaa indeksin LLM-agenttien käyttöön (Claude Desktop, Claude Code ym.).

Toimii stdio-yhteydellä, joten stdoutiin ei saa tulostaa mitään; lokit menevät stderriin.

Virheet kerrotaan kahdelle eri lukijalle. Agentti (ja sitä kautta loppukäyttäjä) saa
ToolError-viestin, joka kertoo mikä ei toimi, ettei käyttäjä voi sitä itse korjata ja ettei
dokumenttien sisällöstä pidä vastata arvaamalla. Ylläpitäjä saa lokiin teknisen syyn ja
korjausohjeen. Muut kuin ToolError-poikkeukset MCP SDK piilottaa agentilta kokonaan
("Error executing tool ..."), joten tunnetut vikatilanteet muunnetaan aina ToolErroriksi.
"""

import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import psycopg
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .config import get_settings
from .db import SchemaMismatchError, connect, ensure_schema
from .embeddings import Embedder, get_embedder
from .parsing import parse
from .reranking import RerankerUnavailableError, get_reranker
from .search import hybrid_search

logging.basicConfig(stream=sys.stderr, level=logging.INFO)
log = logging.getLogger("localrag.mcp")

NOT_USER_FIXABLE = (
    " Vika on palvelun ylläpidon puolella, eikä käyttäjä voi korjata sitä itse."
    " Kerro käyttäjälle, ettei dokumentteja voitu nyt hakea, äläkä vastaa dokumenttien"
    " sisällöstä ilman hakutuloksia."
)
RETRY_LATER = " Uusi yritys myöhemmin voi onnistua."

mcp = MCPServer(
    "local-docs",
    instructions="Hae ja lue käyttäjän paikallisia dokumentteja, jotka localrag on indeksoinut.",
)

_conn: psycopg.Connection | None = None
_embedder: Embedder | None = None


def _get_conn() -> psycopg.Connection:
    global _conn
    if _conn is None or _conn.closed:
        settings = get_settings()
        _conn = connect(settings)
        ensure_schema(_conn, settings)
    return _conn


def _get_embedder() -> Embedder:
    global _embedder
    if _embedder is None:
        _embedder = get_embedder(get_settings())
    return _embedder


def _drop_connection() -> None:
    """Hylkää tietokantayhteyden, jotta seuraava kutsu yrittää yhdistää uudelleen."""
    global _conn
    if _conn is not None:
        try:
            _conn.close()
        except Exception:  # yhteys voi olla jo rikki
            pass
    _conn = None


@contextmanager
def _service_errors() -> Iterator[None]:
    """Muuntaa taustapalveluiden viat agentille ymmärrettäviksi ToolError-viesteiksi."""
    try:
        yield
    except ToolError:
        raise
    except (psycopg.OperationalError, psycopg.InterfaceError) as e:
        # Yhteysvirheet; muut psycopg-virheet (esim. SQL-virhe) ovat ohjelmointivirheitä,
        # eikä niitä naamioida yhteysongelmiksi.
        _drop_connection()
        log.error(
            "Tietokantayhteys epäonnistui: %s. Tarkista, että tietokanta on käynnissä "
            "(scripts/services.sh start) ja LOCALRAG_DATABASE_URL on oikein.",
            e,
        )
        raise ToolError(
            "Dokumenttihaku ei ole juuri nyt käytettävissä: tietokantaan ei saada yhteyttä."
            + NOT_USER_FIXABLE
            + RETRY_LATER
        ) from e
    except SchemaMismatchError as e:
        log.error("%s", e)
        raise ToolError(
            "Dokumenttihaku ei ole käytettävissä: palvelun asetukset eivät vastaa indeksiä."
            + NOT_USER_FIXABLE
        ) from e
    except httpx.HTTPError as e:
        settings = get_settings()
        log.error(
            "Embedding-palvelu (%s, malli %s) ei vastaa: %s. Tarkista, että Ollama on "
            "käynnissä ja malli ladattu (scripts/services.sh start).",
            settings.embedding_provider,
            settings.embedding_model,
            e,
        )
        raise ToolError(
            "Dokumenttihaku ei ole juuri nyt käytettävissä: kysymyksen käsittelyyn tarvittava"
            " kielimallipalvelu ei vastaa." + NOT_USER_FIXABLE + RETRY_LATER
        ) from e


def _reranker_or_none(settings):
    """Reranker, tai None jos se ei ole käytettävissä: haku toimii silloin ilman sitä."""
    try:
        return get_reranker(settings)
    except RerankerUnavailableError as e:
        log.warning("Reranker ei ole käytettävissä, haetaan ilman sitä: %s", e)
        return None


@mcp.tool()
def search_documents(query: str, path_prefix: str | None = None, limit: int = 8) -> list[dict]:
    """Hakee käyttäjän indeksoiduista paikallisista dokumenteista (semanttinen + avainsanahaku).

    Palauttaa osuvimmat tekstipalat tiedostopolun ja osion otsikon kera.
    Vinkkejä: käytä täsmällisiä termejä ja nimiä; kokeile useita muotoiluja (myös suomeksi
    ja englanniksi), jos ensimmäiset tulokset ovat heikkoja; rajaa kansioon path_prefixillä;
    kutsu read_documentia, kun tarvitset koko tiedoston etkä vain katkelmia.
    """
    settings = get_settings()
    with _service_errors():
        hits = hybrid_search(
            _get_conn(),
            _get_embedder(),
            settings,
            query,
            min(limit, 30),
            path_prefix,
            _reranker_or_none(settings),
        )
    return [
        {
            "path": h.path,
            "section": h.heading_path,
            "chunk_index": h.chunk_index,
            "score": round(h.rerank_score if h.rerank_score is not None else h.score, 4),
            "content": h.content,
        }
        for h in hits
    ]


@mcp.tool()
def list_documents(path_prefix: str | None = None, limit: int = 200) -> list[dict]:
    """Listaa indeksoidut dokumentit, valinnaisesti kansiopolun alta."""
    with _service_errors():
        rows = (
            _get_conn()
            .execute(
                """
            SELECT d.path, d.parser, d.indexed_at, count(c.id) AS chunks
            FROM documents d LEFT JOIN chunks c ON c.document_id = d.id
            WHERE (%(prefix)s::text IS NULL OR starts_with(d.path, %(prefix)s))
            GROUP BY d.id ORDER BY d.path LIMIT %(limit)s
            """,
                {"prefix": path_prefix, "limit": min(limit, 1000)},
            )
            .fetchall()
        )
    return [
        {
            "path": r["path"],
            "parser": r["parser"],
            "chunks": r["chunks"],
            "indexed_at": r["indexed_at"].isoformat(),
        }
        for r in rows
    ]


@mcp.tool()
def read_document(path: str, offset: int = 0, max_chars: int = 40000) -> str:
    """Lukee indeksoidun dokumentin koko tekstin (vain indeksoidut tiedostot ovat luettavissa).

    Pitkiä dokumentteja voi lukea osissa offset-parametrin avulla.
    """
    with _service_errors():
        row = _get_conn().execute("SELECT 1 FROM documents WHERE path = %s", (path,)).fetchone()
    if row is None:
        return f"Not an indexed document: {path}"
    if not Path(path).is_file():
        log.warning("Indeksoitua tiedostoa ei löydy levyltä: %s (aja localrag index)", path)
        raise ToolError(
            f"Tiedosto {path} on indeksissä, mutta sitä ei enää löydy levyltä: se on"
            " todennäköisesti poistettu tai siirretty indeksoinnin jälkeen. Kerro tämä käyttäjälle."
        )
    parsed = parse(Path(path))
    if parsed is None:
        return f"Could not parse: {path}"
    text = parsed.text
    part = text[offset : offset + max_chars]
    end = offset + len(part)
    if end < len(text):
        part += f"\n\n[... truncated, {len(text) - end} chars left; use offset={end}]"
    return part


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
