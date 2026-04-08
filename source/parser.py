"""Helpers para parsear listings y fichas de papers de SSRN."""

from __future__ import annotations

import re
from html import unescape
from typing import Optional
from urllib.parse import urlparse
import pandas as pd
from bs4 import BeautifulSoup

from utils import (
    build_network_page_url,
    canonical_paper_url,
    clean_whitespace,
    extract_paper_id,
    is_network_base_url,
    is_ssrn_url,
    normalize_url,
)

STOP_SECTION_HEADINGS = {
    "suggested citation",
    "paper statistics",
    "related ejournals",
    "feedback",
    "recommended papers",
    "jel classification",
}

SKIP_AUTHOR_HEADINGS = {
    "abstract",
    "suggested citation",
    "paper statistics",
    "related ejournals",
    "feedback",
    "download this paper",
    "open pdf in browser",
}

EMBEDDED_SSRN_URL_PATTERNS = (
    r"https?://(?:www\.)?ssrn\.com/[A-Za-z0-9_./%-]+(?:\?[A-Za-z0-9_=&.%\-]+)?",
    r"https?://papers\.ssrn\.com/sol3/[A-Za-z0-9_./%-]+(?:\?[A-Za-z0-9_=&.%\-]+)?",
    r"/sol3/[A-Za-z0-9_./%-]+(?:\?[A-Za-z0-9_=&.%\-]+)?",
    r"(?:DisplayJournalBrowse|DisplayJEL|JELJOUR_Results|papers)\.cfm(?:\?[A-Za-z0-9_=&.%\-]+)?",
)

PAGINATION_PAGE_PATTERN = re.compile(r"\bpage\s+(\d+)\b", flags=re.IGNORECASE)


def get_meta_contents(soup: BeautifulSoup, selectors: list[str]) -> list[str]:
    """Saca valores de metadatos sin repetirlos."""
    values: list[str] = []
    for selector in selectors:
        for tag in soup.select(selector):
            content = clean_whitespace(tag.get("content"))
            if content and content not in values:
                values.append(content)
    return values


def is_paper_url(url: str) -> bool:
    """Comprueba si la URL pinta a ficha de paper."""
    lowered = url.lower()
    if not is_ssrn_url(url):
        return False
    if "abstract=" in lowered:
        return True
    if "abstract_id=" in lowered or "abstractid=" in lowered:
        return True
    return lowered.endswith("/papers.cfm")


def is_listing_url(url: str) -> bool:
    """Comprueba si la URL pinta a listing o pagina de navegacion."""
    if not is_ssrn_url(url):
        return False

    lowered = url.lower()
    blocked_terms = (
        "delivery.cfm",
        "shoppingcart.cfm",
        "login",
        "download",
        ".pdf",
        "mailto:",
        "javascript:",
        "/admin/",
        "/tasks/",
        "/config/",
    )
    if any(term in lowered for term in blocked_terms):
        return False
    if is_paper_url(url):
        return False

    listing_terms = (
        "displayjournalbrowse.cfm",
        "displayjel.cfm",
        "jeljour_results.cfm",
        "results.cfm",
        "ranking_display.cfm",
        "topten",
        "index.cfm/en/",
        "browse",
        "top-authors",
        "top-organizations",
    )
    if any(term in lowered for term in listing_terms):
        return True

    parsed = urlparse(url)
    if parsed.netloc.lower() != "www.ssrn.com":
        return False

    allowed_paths = (
        "/ssrn/",
        "/index.cfm/en/",
    )
    return any(parsed.path.lower().startswith(path) for path in allowed_paths)


def parse_listing_page(html: str, page_url: str) -> dict[str, list[str]]:
    """Rasca enlaces a papers y a listings desde una pagina cualquiera."""
    soup = BeautifulSoup(html, "html.parser")
    content_root = soup.select_one(".main-content") or soup
    paper_links: list[str] = []
    listing_links: list[str] = []
    seen_papers: set[str] = set()
    seen_listings: set[str] = set()

    def add_discovered_url(raw_url: str) -> None:
        """Mete una URL descubierta en la lista que toque sin repetirla."""
        normalized = normalize_url(unescape(raw_url), page_url)
        if not normalized:
            return

        if is_paper_url(normalized):
            canonical = canonical_paper_url(normalized)
            if canonical not in seen_papers:
                paper_links.append(canonical)
                seen_papers.add(canonical)
            return

        if is_listing_url(normalized) and normalized not in seen_listings:
            listing_links.append(normalized)
            seen_listings.add(normalized)

    def add_embedded_urls(blob: str) -> None:
        """Rasca URLs aunque SSRN las haya metido en JS, atributos raros o texto plano."""
        if not blob:
            return

        decoded = unescape(blob)
        for pattern in EMBEDDED_SSRN_URL_PATTERNS:
            for match in re.findall(pattern, decoded, flags=re.IGNORECASE):
                cleaned = match.rstrip("\"' );,]}>")
                add_discovered_url(cleaned)

    for anchor in content_root.select("a[href]"):
        add_discovered_url(anchor.get("href"))

        for attribute_name in ("data-href", "data-url", "onclick"):
            add_embedded_urls(anchor.get(attribute_name, ""))

    for element in content_root.select("[value]"):
        raw_value = clean_whitespace(element.get("value"))
        if raw_value:
            add_discovered_url(raw_value)
            if "displayjournalbrowse.cfm" in page_url.lower() and re.fullmatch(r"\d{4,}", raw_value):
                add_discovered_url(
                    f"https://papers.ssrn.com/sol3/JELJOUR_Results.cfm?form_name=journalBrowse&journal_id={raw_value}"
                )

    for element in content_root.select("[onclick]"):
        add_embedded_urls(element.get("onclick", ""))

    for script in content_root.find_all("script"):
        add_embedded_urls(script.get_text(" ", strip=True))

    add_embedded_urls(str(content_root))

    return {
        "paper_links": paper_links,
        "listing_links": listing_links,
    }


def parse_sidebar_network_links(html: str, page_url: str) -> list[str]:
    """Saca las categorias del menu lateral de SSRN sin meterse en los submenus."""
    soup = BeautifulSoup(html, "html.parser")
    content_root = soup.select_one("#contentdefault.container.has-mobile")
    if content_root is None:
        content_root = soup.select_one("#contentdefault")
    if content_root is None:
        return []

    network_links: list[str] = []
    seen: set[str] = set()

    selectors = (
        ".link-left-side-btn > a.link-left-side[href]",
        ".dropdown-menu a.link-left-side[href]",
    )
    for selector in selectors:
        for anchor in content_root.select(selector):
            normalized = normalize_url(anchor.get("href"), page_url)
            if not normalized or not is_network_base_url(normalized):
                continue
            canonical = build_network_page_url(normalized, page=1, sort=0)
            if canonical in seen:
                continue
            seen.add(canonical)
            network_links.append(canonical)

    return network_links


def parse_network_listing_page(html: str, page_url: str) -> dict[str, object]:
    """Rasca papers y total de paginas desde el wrapper de papers de una categoria."""
    soup = BeautifulSoup(html, "html.parser")
    wrapper = soup.select_one(".wrapper") or soup
    network_root = wrapper.select_one("#network-papers") or soup.select_one("#network-papers")

    paper_links: list[str] = []
    seen_papers: set[str] = set()
    total_pages = 1

    if network_root is None:
        return {
            "paper_links": paper_links,
            "total_pages": total_pages,
        }

    for anchor in network_root.select(".paper .title a[href], ol li .paper a[href]"):
        normalized = normalize_url(anchor.get("href"), page_url)
        if not normalized or not is_paper_url(normalized):
            continue
        canonical = canonical_paper_url(normalized)
        if canonical in seen_papers:
            continue
        seen_papers.add(canonical)
        paper_links.append(canonical)

    pagination = network_root.select_one(".pagination") or wrapper.select_one(".pagination")
    if pagination is not None:
        for anchor in pagination.select("a"):
            label = clean_whitespace(anchor.get("aria-label"))
            match = PAGINATION_PAGE_PATTERN.search(label)
            if match:
                total_pages = max(total_pages, int(match.group(1)))

            text = clean_whitespace(anchor.get_text(" ", strip=True))
            if text.isdigit():
                total_pages = max(total_pages, int(text))

    return {
        "paper_links": paper_links,
        "total_pages": total_pages,
    }


def _looks_like_author_name(text: str) -> bool:
    """Filtro rapido para no confundir encabezados con nombres de autor."""
    lowered = text.lower()
    blocked_tokens = (
        "university",
        "school",
        "department",
        "journal",
        "downloads",
        "abstract views",
        "rank",
        "posted",
        "revised",
        "citation",
        "paper",
        "available at ssrn",
        "http",
        "doi",
        "email",
    )
    if not text or any(token in lowered for token in blocked_tokens):
        return False
    if ":" in text or len(text) > 100:
        return False
    if len(text.split()) > 8:
        return False
    if re.search(r"\d{3,}", text):
        return False
    return bool(re.search(r"[A-Za-z]", text))


def _text_lines(soup: BeautifulSoup) -> list[str]:
    """Parte el texto del HTML en lineas limpias."""
    return [
        clean_whitespace(line)
        for line in soup.get_text("\n").splitlines()
        if clean_whitespace(line)
    ]


def _extract_section_from_lines(lines: list[str], heading: str) -> str:
    """Pilla el bloque de texto que va despues de un encabezado."""
    heading_lower = heading.lower()
    start_index: Optional[int] = None
    for index, line in enumerate(lines):
        if line.lower() == heading_lower:
            start_index = index + 1
            break

    if start_index is None:
        return ""

    collected: list[str] = []
    for line in lines[start_index:]:
        lowered = line.lower()
        if lowered.startswith("keywords:"):
            break
        if lowered in STOP_SECTION_HEADINGS:
            break
        if lowered.startswith(("suggested citation", "paper statistics", "related ejournals", "feedback")):
            break
        collected.append(line)

    return clean_whitespace(" ".join(collected))


def extract_title(soup: BeautifulSoup) -> str:
    """Saca el titulo del paper tirando primero de metadatos."""
    meta_title = get_meta_contents(
        soup,
        [
            "meta[name='citation_title']",
            "meta[property='og:title']",
            "meta[name='dc.title']",
        ],
    )
    if meta_title:
        return meta_title[0]

    heading = soup.find("h1")
    if heading:
        return clean_whitespace(heading.get_text(" ", strip=True))

    if soup.title:
        return clean_whitespace(soup.title.get_text(" ", strip=True))

    return ""


def extract_authors(soup: BeautifulSoup) -> list[str]:
    """Saca los autores con metadatos y, si no, con heuristica simple."""
    meta_authors = get_meta_contents(
        soup,
        [
            "meta[name='citation_author']",
            "meta[name='dc.creator']",
        ],
    )
    if meta_authors:
        return meta_authors

    authors: list[str] = []
    title_element = soup.find("h1")
    if title_element:
        for heading in title_element.find_all_next(["h2", "h3"]):
            text = clean_whitespace(heading.get_text(" ", strip=True))
            normalized = re.sub(r"\s+\(contact author\)$", "", text, flags=re.IGNORECASE)
            lowered = normalized.lower()
            if lowered in SKIP_AUTHOR_HEADINGS:
                break
            if _looks_like_author_name(normalized) and normalized not in authors:
                authors.append(normalized)

    if authors:
        return authors

    lines = _text_lines(soup)
    title = extract_title(soup)
    try:
        start = lines.index(title)
    except ValueError:
        start = 0

    for line in lines[start + 1 :]:
        lowered = line.lower()
        if lowered.startswith(("date written:", "abstract", "keywords:", "suggested citation")):
            break
        if _looks_like_author_name(line) and line not in authors:
            authors.append(line)

    return authors


def extract_abstract(soup: BeautifulSoup) -> str:
    """Extrae el abstract priorizando el DOM visible para evitar cortes y HTML residual de los metadatos."""
    
    #SSRN pone el texto completo dentro de <div class="abstract-text">
    abstract_node = soup.select_one(".abstract-text")
    if abstract_node:
        #eliminaetiquetas HTML ocultas
        return clean_whitespace(abstract_node.get_text(separator=" ", strip=True))
        
    # 2. Prioridad 2: Buscar el encabezado visible 'Abstract' como ancla semántica (Fallback DOM)
    headings = soup.find_all(string=re.compile(r"^\s*Abstract\s*$", re.IGNORECASE))
    for heading in headings:
        parent_div = heading.find_parent("div")
        if parent_div:
            text = clean_whitespace(parent_div.get_text(separator=" ", strip=True))
            # Eliminamos la palabra "Abstract" inicial si se ha capturado
            return re.sub(r"(?i)^Abstract\s*", "", text)

    # Si llegamos aquí, saneamos el string crudo pasándolo por BS4 para purgar etiquetas residuales
    meta_abstract = get_meta_contents(
        soup,
        [
            "meta[name='citation_abstract']",
            "meta[name='description']",
        ],
    )
    if meta_abstract:
        raw_meta = meta_abstract[0]
        clean_meta = BeautifulSoup(raw_meta, "html.parser").get_text(separator=" ", strip=True)
        return clean_whitespace(clean_meta)

    return _extract_section_from_lines(_text_lines(soup), "Abstract")


def extract_keywords(soup: BeautifulSoup) -> list[str]:
    """Saca keywords desde metadatos o desde la linea visible."""
    meta_keywords = get_meta_contents(soup, ["meta[name='keywords']"])
    if meta_keywords:
        parts = re.split(r"[;,]", meta_keywords[0])
        cleaned = [clean_whitespace(part) for part in parts if clean_whitespace(part)]
        if cleaned:
            return cleaned

    for line in _text_lines(soup):
        if line.lower().startswith("keywords:"):
            raw_keywords = clean_whitespace(line.split(":", 1)[1])
            parts = re.split(r"[;,]", raw_keywords)
            return [clean_whitespace(part) for part in parts if clean_whitespace(part)]

    return []


def extract_publication_date(soup: BeautifulSoup) -> str:
    """Saca la fecha mas parecida a publicacion que vea en la ficha."""
    meta_dates = get_meta_contents(
        soup,
        [
            "meta[name='citation_publication_date']",
            "meta[name='dc.date']",
            "meta[name='citation_date']",
        ],
    )
    if meta_dates:
        return meta_dates[0]

    lines = _text_lines(soup)
    for line in lines:
        if line.lower().startswith("date written:"):
            return clean_whitespace(line.split(":", 1)[1])

    for line in lines:
        if line.lower().startswith(("publication date:", "published:")):
            return clean_whitespace(line.split(":", 1)[1])
        if "posted:" in line.lower():
            match = re.search(r"posted:\s*(.+?)(?:last revised:|$)", line, flags=re.IGNORECASE)
            if match:
                return clean_whitespace(match.group(1))

    return ""

def parse_paper_page(html: str, page_url: str) -> Optional[dict[str, str]]:
    """Convierte la ficha del paper en un registro estructurado y limpio para CSV."""
    soup = BeautifulSoup(html, "html.parser")

    # Extracción base
    title_raw = extract_title(soup)
    abstract_raw = extract_abstract(soup)

    if not title_raw and not abstract_raw:
        return None

    title = " ".join(title_raw.split()) if title_raw else ""
    abstract = " ".join(abstract_raw.split()) if abstract_raw else ""

    authors = extract_authors(soup)
    keywords = extract_keywords(soup)
    paper_id = extract_paper_id(page_url)
    ejournals = extract_ejournals(soup)

    # CORRECCIÓN: Extracción y normalización aplicadas en cascada
    raw_date = extract_publication_date(soup)
    normalized_date = normalize_single_date(raw_date)

    record = {
        "title": title,
        "authors": "; ".join(authors),
        "abstract": abstract,
        "publication_date": normalized_date,
        "keywords": "; ".join(keywords),
        "ssrn_url": canonical_paper_url(page_url),
        "paper_id": paper_id or "",
        "networks": " | ".join(ejournals), 
    }
    
    return record

#Contextualización de los papers
def extract_ejournals(soup) -> list[str]:
    """Extrae las redes y eJournals mediante selectores múltiples y anclaje semántico o de URL."""
    journals = []
    
    # Definimos el ruido conocido de la interfaz de SSRN (en minúsculas)
    ui_noise = [
        "view more", "show less", "subscribe", "related ejournals", "paper series",
        "follow", "conference papers", "ssrn solutions", "partners in publishing",
        "jobs & announcements", "special topic hubs", "research paper series"
    ]
    
    # 1. Búsqueda por selectores de clase e ID
    series_boxes = soup.find_all("div", {"class": ["abstract-footer", "ejournals", "related-ejournals"]})
    series_boxes.extend(soup.find_all("div", {"id": ["paper-series", "related-ejournals"]}))
    
    for box in series_boxes:
        for link in box.find_all("a"):
            text = " ".join(link.get_text().split())
            if text and text.lower() not in ui_noise:
                journals.append(text)
                
    if journals:
        return list(set(journals))

    # 2. Búsqueda semántica (Fallback 1)
    headings = soup.find_all(string=re.compile(r"Related eJournals|Paper Series", re.IGNORECASE))
    for heading in headings:
        parent_div = heading.find_parent("div")
        if parent_div:
            for link in parent_div.find_all("a"):
                text = " ".join(link.get_text().split())
                if text and len(text) > 4 and text.lower() not in ui_noise:
                    journals.append(text)

    # 3. Inferencia por patrón de URL (Fallback 2)
    if not journals:
        for link in soup.find_all("a", href=True):
            href = link['href'].lower()
            if "journal_id=" in href or "jeljour_results" in href:
                text = " ".join(link.get_text().split())
                if text and len(text) > 4 and text.lower() not in ui_noise:
                    journals.append(text)
    
    return list(set(journals))

def normalize_single_date(raw_date: str) -> str:
    """Intenta normalizar la fecha acotando el dominio de validez temporal."""
    if not raw_date:
        return ""
    
    cleaned_date = raw_date.strip()
    try:
        parsed = pd.to_datetime(cleaned_date, errors='coerce')
        # Filtro heurístico: Acotamos el dominio para descartar anomalías
        if pd.notna(parsed) and 1900 <= parsed.year <= 2100:
            return parsed.strftime('%Y-%m-%d')
    except Exception:
        pass
        
    # Fallback pasivo: si falla la lógica, devolvemos la cadena cruda
    return cleaned_date