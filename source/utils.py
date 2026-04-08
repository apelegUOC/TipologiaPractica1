"""Utilidades varias para scrapeo responsable en SSRN."""

from __future__ import annotations

import logging
import random
import re
import time
from pathlib import Path
from typing import Optional
from urllib.parse import ParseResult, parse_qs, urlencode, urldefrag, urljoin, urlparse, urlunparse
from urllib.robotparser import RobotFileParser

import requests

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
DEFAULT_MIN_DELAY = 5.0
DEFAULT_MAX_DELAY = 8.0
DEFAULT_TIMEOUT = 30


def configure_logging(level: int = logging.INFO) -> None:
    """Deja el logger listo para que el progreso se vea clarito en consola."""
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def create_session(user_agent: str = USER_AGENT) -> requests.Session:
    """Monta una sesion de requests con cabeceras de navegador realista."""
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Connection": "keep-alive",
        }
    )
    return session


def clean_whitespace(value: Optional[str]) -> str:
    """Quita espacios raros para que el texto quede limpito."""
    if not value:
        return ""
    return re.sub(r"\s+", " ", value).strip()


def sleep_with_jitter(
    min_seconds: float = DEFAULT_MIN_DELAY,
    max_seconds: float = DEFAULT_MAX_DELAY,
    logger: Optional[logging.Logger] = None,
) -> float:
    """Mete una pausa aleatoria para no ir a saco contra el servidor."""
    delay = random.uniform(min_seconds, max_seconds)
    if logger:
        logger.info("Toca esperar %.2f segundos antes de la siguiente peticion.", delay)
    time.sleep(delay)
    return delay


def normalize_url(url: str, base_url: str) -> Optional[str]:
    """Resuelve una URL relativa y le quita el fragmento para no duplicar cosas."""
    if not url:
        return None

    resolved = urljoin(base_url, url.strip())
    resolved, _ = urldefrag(resolved)
    parsed = urlparse(resolved)

    if parsed.scheme not in {"http", "https"}:
        return None

    normalized_path = parsed.path or "/"
    normalized = ParseResult(
        scheme=parsed.scheme,
        netloc=parsed.netloc.lower(),
        path=normalized_path,
        params=parsed.params,
        query=parsed.query,
        fragment="",
    )
    return urlunparse(normalized)


def is_ssrn_url(url: str) -> bool:
    """Dice si la URL cuelga de algun dominio de SSRN."""
    domain = urlparse(url).netloc.lower()
    return domain == "ssrn.com" or domain.endswith(".ssrn.com")


def extract_paper_id(url: str) -> Optional[str]:
    """Saca el ID del paper si aparece en alguno de los formatos conocidos."""
    parsed = urlparse(url)
    query = parse_qs(parsed.query)

    for key in ("abstract_id", "abstractid"):
        values = query.get(key)
        if values:
            return values[0]

    short_match = re.search(r"abstract(?:=|/)(\d+)", url, flags=re.IGNORECASE)
    if short_match:
        return short_match.group(1)

    doi_match = re.search(r"10\.2139/ssrn\.(\d+)", url, flags=re.IGNORECASE)
    if doi_match:
        return doi_match.group(1)

    return None


def canonical_paper_url(url: str) -> str:
    """Pasa cualquier URL de paper al formato canonico de SSRN."""
    paper_id = extract_paper_id(url)
    if paper_id:
        return f"https://papers.ssrn.com/sol3/papers.cfm?abstract_id={paper_id}"
    return url


def extract_network_slug(url: str) -> Optional[str]:
    """Saca el slug de una categoria tipo /index.cfm/en/compscirn/."""
    normalized = normalize_url(url, url)
    if not normalized:
        return None

    parsed = urlparse(normalized)
    if parsed.netloc.lower() != "www.ssrn.com":
        return None

    match = re.match(r"^/index\.cfm/en/([^/]+)/?$", parsed.path, flags=re.IGNORECASE)
    if not match:
        return None

    return clean_whitespace(match.group(1)).lower() or None


def is_network_base_url(url: str) -> bool:
    """Dice si la URL es una categoria de red de SSRN."""
    return extract_network_slug(url) is not None


def build_network_page_url(url: str, page: int = 1, sort: int = 0) -> str:
    """Deja la URL de categoria en el formato canonico con pagina y orden."""
    slug = extract_network_slug(url)
    if not slug:
        normalized = normalize_url(url, url)
        return normalized or url

    query = urlencode(
        {
            "page": max(1, int(page)),
            "sort": int(sort),
        }
    )
    return urlunparse(
        ParseResult(
            scheme="https",
            netloc="www.ssrn.com",
            path=f"/index.cfm/en/{slug}/",
            params="",
            query=query,
            fragment="",
        )
    )


def looks_like_challenge(html: str, status_code: Optional[int] = None) -> bool:
    """Huele las paginas tipicas de challenge de Cloudflare."""
    markers = (
        "just a moment",
        "un momento",
        "__cf_chl",
        "challenge-error-text",
        "cf_chl_opt",
        "enable javascript and cookies to continue",
    )
    lowered = html.lower() if html else ""
    if status_code == 403 and any(marker in lowered for marker in markers):
        return True
    return any(marker in lowered for marker in markers)


def ensure_parent_dir(path: Path) -> None:
    """Crea la carpeta destino si aun no existe."""
    path.parent.mkdir(parents=True, exist_ok=True)


def fetch_robots_policy(
    session: requests.Session,
    robots_url: str,
    timeout: int = DEFAULT_TIMEOUT,
) -> tuple[Optional[RobotFileParser], float]:
    """Baja el robots.txt y devuelve parser mas crawl-delay."""
    try:
        response = session.get(robots_url, timeout=timeout)
        response.raise_for_status()
    except requests.RequestException:
        return None, DEFAULT_MIN_DELAY

    parser = RobotFileParser()
    parser.set_url(robots_url)
    parser.parse(response.text.splitlines())

    crawl_delay = DEFAULT_MIN_DELAY
    match = re.search(r"(?im)^crawl-delay:\s*(\d+(?:\.\d+)?)\s*$", response.text)
    if match:
        crawl_delay = max(DEFAULT_MIN_DELAY, float(match.group(1)))

    return parser, crawl_delay
