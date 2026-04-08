"""Crawler principal para rascar SSRN con calma y sin liarla."""

from __future__ import annotations

import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import json
import platform
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse
import csv

import pandas as pd
import requests
from bs4 import BeautifulSoup

from parser import (
    is_listing_url,
    is_paper_url,
    parse_listing_page,
    parse_network_listing_page,
    parse_paper_page,
    parse_sidebar_network_links,
    extract_paper_id, #Para el chequeo de IDs pre-descarga
)
from utils import (
    DEFAULT_MAX_DELAY,
    DEFAULT_MIN_DELAY,
    DEFAULT_TIMEOUT,
    USER_AGENT,
    build_network_page_url,
    canonical_paper_url,
    clean_whitespace,
    create_session,
    ensure_parent_dir,
    extract_network_slug,
    fetch_robots_policy,
    is_network_base_url,
    is_ssrn_url,
    looks_like_challenge,
    normalize_url,
    sleep_with_jitter,
)


@dataclass
class FetchResult:
    """Guarda lo basico de una descarga."""

    url: str
    html: str
    status_code: int
    method: str


class SSRNScraper:
    """Scraper prudente para SSRN."""

    BROWSER_CANDIDATES = {
        "chrome": [
            # Windows
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            "chrome.exe",
            # Linux / Ubuntu
            "google-chrome",
            "google-chrome-stable",
            "chromium-browser",
            "chromium",
        ],
        "edge": [
            # Windows
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            "msedge.exe",
            # Linux / Ubuntu
            "microsoft-edge",
            "microsoft-edge-stable",
        ],
    }

    DEFAULT_SEED_URLS = [
        "https://www.ssrn.com/index.cfm/en/rps/",
    ]

    OUTPUT_COLUMNS = [
        "category",
        "title",
        "authors",
        "abstract",
        "publication_date",
        "keywords",
        "ssrn_url",
        "paper_id",
        "networks",  # NUEVA COLUMNA
        "scraped_at",  # NUEVA COLUMNA
    ]

    def __init__(
        self,
        max_pages: int = 0,
        max_category_pages: int = 0,
        max_papers_per_page: int = 0,
        output_file: Optional[Path] = None,
        autosave_on_record: bool = True,
        user_agent: str = USER_AGENT,
        min_delay: float = DEFAULT_MIN_DELAY,
        max_delay: float = DEFAULT_MAX_DELAY,
        max_retries: int = 3,
        timeout: int = DEFAULT_TIMEOUT,
        browser_mode: str = "auto",
        headless: bool = True,
        challenge_wait_seconds: int = 10,
        manual_challenge: bool = False,
        debugger_address: Optional[str] = None,
        auto_launch_browser: bool = False,
        browser_path: Optional[str] = None,        # NUEVO
        browser_name: str = "custom_browser",      # NUEVO
        session_timestamp: Optional[str] = None    # NUEVO
    ) -> None:
        
        # ASIGNACIÓN DIRECTA SIN LEER JSON
        self.max_pages = None if max_pages <= 0 else max_pages
        self.max_category_pages = None if max_category_pages <= 0 else max_category_pages
        self.max_papers_per_page = None if max_papers_per_page <= 0 else max_papers_per_page
        self.output_file = Path(output_file) if output_file else None
        
        self.browser_mode = browser_mode
        self.headless = headless
        self.autosave_on_record = autosave_on_record
        self.min_delay = max(DEFAULT_MIN_DELAY, min_delay)
        self.max_delay = max(self.min_delay, max_delay)
        self.max_retries = max_retries
        self.timeout = timeout

        self.user_agent = user_agent
        self.challenge_wait_seconds = challenge_wait_seconds
        self.manual_challenge = manual_challenge
        self.debugger_address = debugger_address
        self.auto_launch_browser = auto_launch_browser

        self.browser_path = browser_path
        self.browser_name = browser_name
        self.session_timestamp = session_timestamp or ""

        self.logger = logging.getLogger(self.__class__.__name__)
        self.session = create_session(user_agent)
        self.driver = None
        self.driver_name: Optional[str] = None
        self.launched_browser_name: Optional[str] = None
        self.launched_browser_process: Optional[subprocess.Popen] = None
        self.launched_browser_profile_dir: Optional[Path] = None
        self.last_request_at = 0.0

        self.robot_parsers: dict[str, object] = {}
        self.crawl_delays: dict[str, float] = {}
        self.host_preferences: dict[str, str] = {}

        self.records: list[dict[str, str]] = []
        self.record_keys: set[str] = set()
        self.attempted_urls: set[str] = set()
        self.visited_urls: set[str] = set()
        self.queued_urls: set[str] = set()
        self.failed_urls: set[str] = set()
        self.discovered_paper_urls: set[str] = set()
        self.blocked_paper_urls: set[str] = set()
        self.discovered_network_urls: set[str] = set()
        self.expanded_network_roots: set[str] = set()
        self.processed_network_roots: set[str] = set()

        self._load_robots_policies()
        self._load_existing_output_index()

    @staticmethod
    def _is_display_journal_browse_url(url: str) -> bool:
        """Dice si la URL es la pagina grande del arbol de eLibrary."""
        return "displayjournalbrowse.cfm" in url.lower()

    @staticmethod
    def _network_root_key(url: str) -> str:
        """Se queda con una clave estable para una categoria de red."""
        slug = extract_network_slug(url)
        if slug:
            return slug
        return normalize_url(url, url) or url

    @staticmethod
    def _network_page_number(url: str) -> int:
        """Saca el numero de pagina de una categoria ya paginada."""
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        raw_value = clean_whitespace(query.get("page", ["1"])[0])
        try:
            return max(1, int(raw_value))
        except ValueError:
            return 1

    def _load_robots_policies(self) -> None:
        """Carga los robots de los subdominios que tocamos."""
        for robots_url in (
            "https://ssrn.com/robots.txt",
            "https://www.ssrn.com/robots.txt",
            "https://papers.ssrn.com/robots.txt",
            "https://hq.ssrn.com/robots.txt",
        ):
            parser, crawl_delay = fetch_robots_policy(self.session, robots_url, timeout=self.timeout)
            domain = urlparse(robots_url).netloc.lower()
            if parser is None:
                self.logger.warning("No pude cargar robots.txt de %s. Ese dominio se saltara.", domain)
                continue
            self.robot_parsers[domain] = parser
            self.crawl_delays[domain] = max(self.min_delay, crawl_delay)

    def close(self) -> None:
        """Cierra el navegador si estaba abierto."""
        if self.driver is not None:
            self.driver.quit()
            self.driver = None
        if self.launched_browser_process is not None and self.launched_browser_process.poll() is None:
            self.launched_browser_process.terminate()
            try:
                self.launched_browser_process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.launched_browser_process.kill()
        self.launched_browser_process = None
        if self.launched_browser_profile_dir is not None:
            shutil.rmtree(self.launched_browser_profile_dir, ignore_errors=True)
            self.launched_browser_profile_dir = None

    def _load_existing_output_index(self) -> None:
        """Carga los IDs ya guardados para no duplicar autosaves en el CSV."""
        if self.output_file is None or not self.output_file.exists() or self.output_file.stat().st_size == 0:
            return

        try:
            existing_frame = pd.read_csv(self.output_file)
        except Exception as exc:
            self.logger.warning("No pude leer el CSV existente para preparar el indice de deduplicacion: %s", exc)
            return

        if existing_frame.empty:
            return

        if "paper_id" not in existing_frame.columns:
            existing_frame["paper_id"] = ""
        if "ssrn_url" not in existing_frame.columns:
            existing_frame["ssrn_url"] = ""

        existing_frame["paper_id"] = existing_frame["paper_id"].fillna("").astype(str)
        existing_frame["ssrn_url"] = existing_frame["ssrn_url"].fillna("").astype(str).map(canonical_paper_url)
        existing_frame["_dedupe_key"] = existing_frame["paper_id"].where(
            existing_frame["paper_id"] != "",
            existing_frame["ssrn_url"],
        )

        loaded_keys = {
            clean_whitespace(key)
            for key in existing_frame["_dedupe_key"].tolist()
            if clean_whitespace(str(key))
        }
        self.record_keys.update(loaded_keys)
        if loaded_keys:
            self.logger.info("He cargado %s papers ya existentes desde %s para no duplicarlos.", len(loaded_keys), self.output_file)

    def _delay_before_request(self, url: str) -> None:
        """Respeta el crawl-delay antes de tirar la siguiente URL."""
        domain = urlparse(url).netloc.lower()
        required_delay = self.crawl_delays.get(domain, self.min_delay)
        elapsed = time.monotonic() - self.last_request_at
        if self.last_request_at and elapsed < required_delay:
            wait_for = required_delay - elapsed
            self.logger.info("Toca esperar %.2f segundos para respetar crawl-delay antes de %s", wait_for, url)
            time.sleep(wait_for)
        self.last_request_at = time.monotonic()

    def _post_request_pause(self) -> None:
        """Mete una pausa aleatoria despues de cada descarga."""
        sleep_with_jitter(self.min_delay, self.max_delay, logger=self.logger)

    def _can_fetch(self, url: str) -> bool:
        """Pregunta a robots.txt si esta URL se puede pedir."""
        domain = urlparse(url).netloc.lower()
        parser = self.robot_parsers.get(domain)
        if parser is None:
            return False
        return parser.can_fetch(self.user_agent, url)

    def _port_is_open(self, host: str, port: int) -> bool:
        """Comprueba si hay algo escuchando en host:puerto."""
        try:
            with socket.create_connection((host, port), timeout=1):
                return True
        except OSError:
            return False

    def _pick_debug_port(self, host: str = "127.0.0.1", start_port: int = 9222) -> int:
        """Busca un puerto libre para la depuracion remota."""
        for port in range(start_port, start_port + 20):
            if not self._port_is_open(host, port):
                return port
        raise RuntimeError("No encontre un puerto libre para depuracion remota entre 9222 y 9241.")

    def _find_browser_executable(self) -> tuple[str, str]:
        """Encuentra Chrome y, si no esta, Edge. Usa la ruta inyectada si existe."""
        
        # 1. Usar la ruta explícita si el orquestador (main.py) nos la ha inyectado
        if getattr(self, 'browser_path', None) and os.path.exists(self.browser_path):
            return self.browser_name, self.browser_path

        # 2. Búsqueda automática por candidatos
        for browser_name in ("chrome", "edge"):
            for candidate in self.BROWSER_CANDIDATES[browser_name]:
                # shutil.which busca en el PATH (efectivo en Ubuntu)
                # os.path.isabs verifica si es una ruta absoluta (efectivo en Windows)
                resolved = shutil.which(candidate) if not os.path.isabs(candidate) else candidate
                
                if resolved and os.path.exists(resolved):
                    return browser_name, resolved

        raise RuntimeError("No encontré Chrome ni Edge instalados en las rutas habituales ni en el PATH.")
    
    def _launch_debug_browser(self, start_url: str) -> None:
        """Lanza un navegador visible con depuracion remota y perfil temporal."""
        if self.debugger_address:
            return
        if self.launched_browser_process is not None and self.launched_browser_process.poll() is None:
            return

        browser_name, executable = self._find_browser_executable()
        host = "127.0.0.1"
        port = self._pick_debug_port(host=host)
        profile_dir = Path(tempfile.mkdtemp(prefix=f"ssrn_{browser_name}_debug_"))
        
        args = [
            executable,
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile_dir}",
            "--new-window",
            "--no-first-run",               # Evitar pop-up de primera sesión
            "--no-default-browser-check",   # Evitar pop-up de primera sesión
        ]

        # --- DISTINCIÓN EXPLÍCITA UBUNTU / LINUX ---
        if platform.system() == "Linux":
            self.logger.info("Aplicando parches de estabilidad para Linux (shm y sandbox).")
            args.extend([
                "--disable-dev-shm-usage", # Soluciona 'Failed global descriptor lookup'
                "--no-sandbox",            # Evita problemas de permisos en namespaces de Linux
                "--disable-gpu",           # Evita errores de VAAPI/drivers de video
            ])
        # -------------------------------------------

        args.append(start_url)

        self.logger.info("Voy a lanzar %s en modo visible para engancharme por depuracion remota.", browser_name)
        self.launched_browser_process = subprocess.Popen(args)
        self.launched_browser_name = browser_name
        self.launched_browser_profile_dir = profile_dir
        self.debugger_address = f"{host}:{port}"

        deadline = time.time() + 20
        while time.time() < deadline:
            if self._port_is_open(host, port):
                self.logger.info("El navegador ya esta escuchando en %s.", self.debugger_address)
                return
            time.sleep(0.5)

        raise RuntimeError(f"Lance {browser_name}, pero no lo vi escuchando en {self.debugger_address}.")

    def _get_driver(self, start_url: Optional[str] = None):
        """Arranca un navegador Selenium intentando no meter ruido en consola."""
        if self.driver is not None:
            return self.driver

        try:
            from selenium import webdriver
            from selenium.webdriver.chrome.options import Options as ChromeOptions
            from selenium.webdriver.chrome.service import Service as ChromeService
            from selenium.webdriver.edge.options import Options as EdgeOptions
            from selenium.webdriver.edge.service import Service as EdgeService
        except ImportError as exc:
            raise RuntimeError("Selenium no esta instalado. Instala antes requirements.txt.") from exc

        browser_errors: list[str] = []
        browser_builders = [
            ("chrome", webdriver.Chrome, ChromeOptions, ChromeService),
            ("edge", webdriver.Edge, EdgeOptions, EdgeService),
        ]

        if self.auto_launch_browser and not self.debugger_address and not self.headless:
            self._launch_debug_browser(start_url or self.DEFAULT_SEED_URLS[0])

        for name, builder, options_class, service_class in browser_builders:
            try:
                options = options_class()
                
                options.add_argument("--no-first-run") #Evitamos pop-up de inicio
                options.add_argument("--no-default-browser-check") #Evitamos pop-up de inicio
                # -------------------------------

                if self.debugger_address:
                    if hasattr(options, "add_experimental_option"):
                        options.add_experimental_option("debuggerAddress", self.debugger_address)
                else:
                    if self.headless:
                        options.add_argument("--headless=new")
                    options.add_argument("--disable-gpu")
                    options.add_argument("--disable-dev-shm-usage")
                    options.add_argument("--disable-logging")
                    options.add_argument("--log-level=3")
                    options.add_argument("--silent")
                    options.add_argument("--window-size=1600,1200")
                    options.add_argument(f"--user-agent={self.user_agent}")
                    if hasattr(options, "add_experimental_option"):
                        options.add_experimental_option("excludeSwitches", ["enable-logging"])

                service_kwargs = {"log_output": os.devnull}
                if hasattr(subprocess, "CREATE_NO_WINDOW"):
                    service_kwargs["creation_flags"] = subprocess.CREATE_NO_WINDOW
                service = service_class(**service_kwargs)

                self.driver = builder(options=options, service=service)
                self.driver_name = name
                if self.debugger_address:
                    self.logger.info("Estoy usando Selenium con %s enganchado a %s.", name, self.debugger_address)
                else:
                    self.logger.info("Estoy usando Selenium con %s.", name)
                self._handle_cookies(self.driver)
                return self.driver
            except Exception as exc:
                browser_errors.append(f"{name}: {exc}")

        raise RuntimeError("No pude arrancar Selenium. " + " | ".join(browser_errors))

    def _fetch_with_requests(self, url: str) -> Optional[FetchResult]:
        """Descarga una pagina con requests."""
        self._delay_before_request(url)
        response = self.session.get(url, timeout=self.timeout, allow_redirects=True)
        self._post_request_pause()

        if looks_like_challenge(response.text, response.status_code):
            self.logger.warning("Requests se ha comido un challenge en %s.", response.url)
            return None
        if response.status_code >= 400:
            raise requests.HTTPError(f"HTTP {response.status_code} para {response.url}")

        return FetchResult(url=response.url, html=response.text, status_code=response.status_code, method="requests")

    def _wait_for_challenge_to_clear(self, driver) -> bool:
        """Espera un rato a ver si el challenge desaparece solo."""
        self.logger.warning(
            "He detectado Cloudflare. Espero %s segundos antes de seguir sin tocar nada.",
            self.challenge_wait_seconds,
        )
        time.sleep(self.challenge_wait_seconds)
        return not looks_like_challenge(driver.page_source)

    def _resolve_challenge_manually(self, driver, url: str) -> bool:
        """Te deja pasar Cloudflare a mano cuando el navegador va en visible."""
        self.logger.warning("Cloudflare ha plantado un challenge en %s.", url)
        self.logger.warning("El intento automatico no ha bastado, asi que si quieres puedes resolverlo tu.")
        if not sys.stdin or not sys.stdin.isatty():
            self.logger.warning("No veo una consola interactiva, asi que pruebo a esperar sin pedir ENTER.")
            return self._wait_for_challenge_to_clear(driver)
        self.logger.warning("No puedo darle al challenge por ti ni marcarlo como valido automaticamente.")
        self.logger.warning("Me quedo esperando en esta misma URL hasta que lo pases o me escribas 'skip'.")

        while True:
            prompt = "Pulsa ENTER cuando veas la pagina real o escribe 'skip' para saltar esta URL: "
            try:
                answer = input(prompt).strip().lower()
            except EOFError:
                self.logger.warning("No pude pedir confirmacion manual por consola, asi que sigo sin esa ayuda.")
                return False

            if answer == "skip":
                self.logger.warning("Vale, salto esta URL porque me lo has pedido.")
                return False

            if self._wait_for_challenge_to_clear(driver):
                self.logger.info("Parece que el challenge ya esta resuelto. Seguimos con la misma URL.")
                return True

            self.logger.warning("Sigue saliendo Cloudflare en %s. Intentalo otra vez o escribe 'skip'.", url)

    def _prepare_listing_page_in_browser(self, driver, url: str) -> None:
        """Abre el arbol de browse cuando SSRN lo deja plegado y asi vemos mas journals."""
        lowered = url.lower()
        if "displayjournalbrowse.cfm" not in lowered:
            return

        try:
            from selenium.webdriver.common.by import By
        except ImportError:
            return

        self.logger.info("Estoy intentando desplegar el arbol de Browse eLibrary para descubrir mas journals.")

        def count_main_content_links() -> int:
            """Cuenta los enlaces visibles de la zona que de verdad nos interesa."""
            try:
                return int(
                    driver.execute_script(
                        """
                        const root = document.querySelector('.main-content');
                        if (!root) {
                            return document.querySelectorAll('a[href]').length;
                        }
                        return root.querySelectorAll('a[href]').length;
                        """
                    )
                )
            except Exception:
                return 0

        def count_plus_toggles_in_html() -> int:
            """Mira el HTML actual y cuenta cuantos plus.gif quedan en main-content."""
            try:
                soup = BeautifulSoup(driver.page_source, "html.parser")
                root = soup.select_one(".main-content") or soup
                return sum(
                    1
                    for image in root.select("img[src]")
                    if "plus.gif" in (image.get("src") or "").lower()
                )
            except Exception:
                return 0

        def click_next_plus_toggle() -> dict[str, object]:
            """Hace click en el siguiente plus.gif y devuelve info util para los logs."""
            try:
                result = driver.execute_script(
                    """
                    const root = document.querySelector('.main-content');
                    if (!root) {
                        return {clicked: false, label: ''};
                    }

                    const isVisible = (element) => {
                        const style = window.getComputedStyle(element);
                        const rect = element.getBoundingClientRect();
                        return style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 0 && rect.height > 0;
                    };

                    const toggles = [...root.querySelectorAll('img[src]')]
                        .filter((img) => {
                            const src = (img.getAttribute('src') || '').toLowerCase();
                            return src.includes('plus.gif');
                        });

                    if (!toggles.length) {
                        return {clicked: false, label: ''};
                    }

                    const target = toggles.find((img) => isVisible(img)) || toggles[0];
                    const node = target.closest('.node') || target.parentElement || target;
                    const label = (node.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 120);

                    target.scrollIntoView({block: 'center'});
                    const clickable = target.closest('a') || target;
                    clickable.click();
                    return {clicked: true, label};
                    """
                )
                if isinstance(result, dict):
                    return {
                        "clicked": bool(result.get("clicked")),
                        "label": str(result.get("label", "")),
                    }
                return {"clicked": False, "label": ""}
            except Exception:
                return {"clicked": False, "label": ""}

        links_before = count_main_content_links()
        plus_before = count_plus_toggles_in_html()
        self.logger.info(
            "Fase de despliegue: empiezo con %s plus.gif y %s enlaces en .main-content.",
            plus_before,
            links_before,
        )

        total_toggle_clicks = 0
        max_toggle_clicks = 1200
        stalled_rounds = 0
        plus_count = plus_before
        link_count = links_before
        while plus_count > 0 and total_toggle_clicks < max_toggle_clicks and stalled_rounds < 8:
            click_info = click_next_plus_toggle()
            if click_info["clicked"]:
                total_toggle_clicks += 1
                self.logger.info(
                    "Abriendo '+' %s. Quedaban %s plus.gif. Nodo: %s",
                    total_toggle_clicks,
                    plus_count,
                    click_info["label"] or "(sin texto visible)",
                )
                time.sleep(1.0)
            else:
                self.logger.info("No he podido clicar ningun '+' en esta ronda. Reviso el HTML otra vez.")
                time.sleep(1.2)

            new_plus_count = count_plus_toggles_in_html()
            new_link_count = count_main_content_links()
            self.logger.info(
                "Tras la espera: plus.gif en HTML=%s, enlaces en .main-content=%s.",
                new_plus_count,
                new_link_count,
            )

            if new_plus_count == plus_count and new_link_count == link_count:
                stalled_rounds += 1
            else:
                stalled_rounds = 0

            plus_count = new_plus_count
            link_count = new_link_count

        plus_after = plus_count

        if total_toggle_clicks >= max_toggle_clicks:
            self.logger.warning(
                "He parado la expansion del arbol al llegar a %s clics para no quedarme aqui eternamente.",
                max_toggle_clicks,
            )
        elif plus_after > 0 and stalled_rounds >= 8:
            self.logger.warning(
                "Sigo viendo %s plus.gif en el HTML, pero el DOM ya no cambia. Lo dejo aqui para no entrar en bucle.",
                plus_after,
            )

        if total_toggle_clicks:
            time.sleep(1.5)
        links_after = count_main_content_links()

        self.logger.info(
            "Browse eLibrary preparado: enlaces en main-content %s -> %s, plus.gif en HTML %s -> %s, %s clics de despliegue.",
            links_before,
            links_after,
            plus_before,
            plus_after,
            total_toggle_clicks,
        )

    def _wait_for_network_listing_in_browser(self, driver, url: str) -> None:
        """Espera a que una categoria pinte papers o paginacion antes de parsearla."""
        if not is_network_base_url(url):
            return

        try:
            from selenium.webdriver.support.ui import WebDriverWait
        except ImportError:
            return

        def listing_ready(browser) -> bool:
            try:
                return bool(
                    browser.execute_script(
                        """
                        const root = document.querySelector('#network-papers');
                        if (!root) {
                            return false;
                        }
                        const paperCount = root.querySelectorAll('.paper .title a[href]').length;
                        const paginationCount = root.querySelectorAll('.pagination a').length;
                        const hasTotal = !!root.querySelector('.total');
                        return paperCount > 0 || paginationCount > 0 || hasTotal;
                        """
                    )
                )
            except Exception:
                return False

        try:
            WebDriverWait(driver, 15).until(listing_ready)
        except Exception:
            self.logger.warning(
                "Categoria %s: el wrapper #network-papers no ha pintado papers ni paginacion dentro de la espera prevista.",
                url,
            )

        try:
            paper_count, pagination_count = driver.execute_script(
                """
                const root = document.querySelector('#network-papers');
                if (!root) {
                    return [0, 0];
                }
                return [
                    root.querySelectorAll('.paper .title a[href]').length,
                    root.querySelectorAll('.pagination a').length
                ];
                """
            )
            self.logger.info(
                "Categoria %s: tras esperar al render veo %s papers visibles y %s enlaces de paginacion.",
                url,
                paper_count,
                pagination_count,
            )
        except Exception:
            pass

    def _fetch_with_browser(self, url: str) -> Optional[FetchResult]:
        """Descarga una pagina con Selenium."""
        from selenium.webdriver.support.ui import WebDriverWait

        driver = self._get_driver(url)
        self._delay_before_request(url)
        driver.get(url)
        WebDriverWait(driver, self.timeout).until(
            lambda browser: browser.execute_script("return document.readyState") == "complete"
        )

        html = driver.page_source
        if looks_like_challenge(html):
            if self._wait_for_challenge_to_clear(driver):
                html = driver.page_source
            elif self.manual_challenge and not self.headless:
                self._resolve_challenge_manually(driver, url)
                html = driver.page_source
            else:
                self.logger.warning(
                    "Cloudflare sigue ahi en %s tras esperar %s segundos. "
                    "Como el modo manual no esta activado, salto esta URL y sigo con la siguiente.",
                    driver.current_url,
                    self.challenge_wait_seconds,
                )

            if looks_like_challenge(html):
                self._post_request_pause()
                self.logger.warning("El challenge sigue ahi en %s.", driver.current_url)
                return None

        if is_listing_url(driver.current_url):
            self._prepare_listing_page_in_browser(driver, driver.current_url)
            self._wait_for_network_listing_in_browser(driver, driver.current_url)
            html = driver.page_source

        self._post_request_pause()
        return FetchResult(url=driver.current_url, html=html, status_code=200, method="selenium")

    def fetch_page(self, url: str) -> Optional[FetchResult]:
        """Baja una URL con reintentos y fallback entre requests y Selenium."""
        host = urlparse(url).netloc.lower()
        preference = self.host_preferences.get(host, "requests")

        if self.browser_mode == "requests":
            method_order = ["requests"]
        elif self.browser_mode == "selenium":
            method_order = ["selenium"]
        elif preference == "selenium":
            method_order = ["selenium", "requests"]
        else:
            method_order = ["requests", "selenium"]

        for attempt in range(1, self.max_retries + 1):
            for method in method_order:
                try:
                    if method == "requests":
                        result = self._fetch_with_requests(url)
                    else:
                        result = self._fetch_with_browser(url)
                except requests.RequestException as exc:
                    self.logger.warning(
                        "Intento %s/%s fallido para %s por %s: %s",
                        attempt,
                        self.max_retries,
                        url,
                        method,
                        exc,
                    )
                    continue
                except Exception as exc:
                    self.logger.warning(
                        "Intento %s/%s fallido para %s por %s: %s",
                        attempt,
                        self.max_retries,
                        url,
                        method,
                        exc,
                    )
                    continue

                if result is not None:
                    self.host_preferences[host] = result.method
                    return result

            if attempt < self.max_retries:
                self.logger.warning("Voy a reintentar %s tras el intento %s/%s.", url, attempt, self.max_retries)

        self.host_preferences[host] = "selenium"
        return None

    def _queue_link(self, queue: deque[str], url: str) -> None:
        """Mete una URL en la cola si merece la pena y robots la deja pasar."""
        normalized = normalize_url(url, url)
        if not normalized:
            return

        if is_network_base_url(normalized):
            normalized = build_network_page_url(
                normalized,
                page=self._network_page_number(normalized),
                sort=0,
            )
        elif is_paper_url(normalized):
            normalized = canonical_paper_url(normalized)

        if normalized in self.visited_urls or normalized in self.queued_urls or normalized in self.failed_urls:
            return
        if not is_ssrn_url(normalized):
            return
        if not (is_listing_url(normalized) or is_paper_url(normalized)):
            return
        if not self._can_fetch(normalized):
            self.logger.info("Esta URL la salto porque robots.txt no la deja: %s", normalized)
            return
        queue.append(normalized)
        self.queued_urls.add(normalized)

    def _record_discovered_papers(self, paper_links: list[str]) -> None:
        """Guarda las URLs de papers descubiertas aunque luego se bloqueen."""
        for paper_link in paper_links:
            self.discovered_paper_urls.add(canonical_paper_url(paper_link))

    def _record_discovered_networks(self, network_links: list[str]) -> None:
        """Guarda las categorias detectadas en el menu lateral."""
        for network_link in network_links:
            self.discovered_network_urls.add(build_network_page_url(network_link, page=1, sort=0))

    def _handle_cookies(self, driver) -> None:
        """Busca y acepta el banner de cookies de OneTrust (SSRN)."""
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait
        from selenium.webdriver.support import expected_conditions as EC
        
        try:
            # SSRN usa OneTrust. El ID del botón suele ser 'onetrust-accept-btn-handler'
            wait = WebDriverWait(driver, 8)
            accept_btn = wait.until(EC.element_to_be_clickable((By.ID, "onetrust-accept-btn-handler")))
            accept_btn.click()
            self.logger.info("Banner de cookies detectado y aceptado.")
            time.sleep(1) # Pausa para que el overlay desaparezca del DOM
        except Exception:
            # Si no aparece, es normal (quizás ya se aceptó en el perfil temporal)
            self.logger.debug("No se encontró banner de cookies o no fue necesario interactuar.")

    def _process_network_listing(
        self,
        html: str,
        page_url: str,
        network_queue: deque[str],
        paper_queue: deque[str],
    ) -> None:
        """Procesa una categoria SSRN: lateral, paginacion y papers visibles."""
        sidebar_links = parse_sidebar_network_links(html, page_url)
        self._record_discovered_networks(sidebar_links)
        for network_link in sidebar_links:
            self._queue_link(network_queue, network_link)

        listing_data = parse_network_listing_page(html, page_url)
        paper_links = list(listing_data.get("paper_links", []))
        total_pages = int(listing_data.get("total_pages", 1) or 1)

        self._record_discovered_papers(paper_links)
        for paper_link in paper_links:
            self._queue_link(paper_queue, paper_link)

        network_root = build_network_page_url(page_url, page=1, sort=0)
        current_page = self._network_page_number(page_url)
        total_pages = max(total_pages, current_page)

        if network_root not in self.expanded_network_roots:
            for page_number in range(1, total_pages + 1):
                page_url_candidate = build_network_page_url(network_root, page=page_number, sort=0)
                if page_url_candidate == build_network_page_url(page_url, page=current_page, sort=0):
                    continue
                self._queue_link(network_queue, page_url_candidate)
            self.expanded_network_roots.add(network_root)

        self.logger.info(
            "Categoria %s: pagina %s/%s, %s papers visibles en el wrapper, %s categorias laterales detectadas.",
            extract_network_slug(page_url) or page_url,
            current_page,
            total_pages,
            len(paper_links),
            len(sidebar_links),
        )

    def _crawl_network_root(
        self,
        network_root: str,
        network_queue: deque[str],
        target_pages: str | int,
    ) -> None:
        """Barre primero todas las paginas de una categoria y luego entra a cada paper."""
        network_root = build_network_page_url(network_root, page=1, sort=0)
        if network_root in self.processed_network_roots:
            return

        category_slug = extract_network_slug(network_root) or network_root
        staged_paper_queue: deque[str] = deque()
        staged_paper_seen: set[str] = set()
        category_paper_attempt_index = 0
        category_papers_saved = 0

        current_page = 1
        total_pages: Optional[int] = None
        pages_swept = 0
        completed_full_sweep = False

        while total_pages is None or current_page <= total_pages:
            if self.max_category_pages is not None and pages_swept >= self.max_category_pages:
                self.logger.info(
                    "Categoria %s: paro el barrido al llegar al limite debug de %s paginas por categoria.",
                    category_slug,
                    self.max_category_pages,
                )
                break

            if self.max_pages is not None and len(self.attempted_urls) >= self.max_pages:
                self.logger.warning(
                    "Categoria %s: me he quedado sin margen de URLs justo en la fase de barrido.",
                    category_slug,
                )
                return

            page_url = build_network_page_url(network_root, page=current_page, sort=0)
            if page_url in self.visited_urls or page_url in self.failed_urls or page_url in self.attempted_urls:
                current_page += 1
                continue

            self.attempted_urls.add(page_url)
            self.logger.info(
                "Categoria %s: guardo los papers visibles de la pagina %s/%s y luego salto a la siguiente: %s",
                category_slug,
                current_page,
                total_pages if total_pages is not None else "?",
                page_url,
            )

            fetched = self.fetch_page(page_url)
            if fetched is None:
                self.failed_urls.add(page_url)
                self.logger.warning(
                    "Categoria %s: la pagina %s no ha cargado. Intento seguir con la siguiente si ya conozco el total.",
                    category_slug,
                    current_page,
                )
                if total_pages is None:
                    return
                current_page += 1
                continue

            normalized_final = normalize_url(fetched.url, fetched.url) or fetched.url
            normalized_final = build_network_page_url(
                normalized_final,
                page=self._network_page_number(normalized_final),
                sort=0,
            )
            self.visited_urls.add(normalized_final)

            sidebar_links = parse_sidebar_network_links(fetched.html, normalized_final)
            self._record_discovered_networks(sidebar_links)
            for network_link in sidebar_links:
                candidate_root = build_network_page_url(network_link, page=1, sort=0)
                if candidate_root == network_root:
                    continue
                self._queue_link(network_queue, candidate_root)

            listing_data = parse_network_listing_page(fetched.html, normalized_final)
            visible_paper_links = list(listing_data.get("paper_links", []))
            
            #FILTRO PREVIO para quedarnos solo con los papers que NO están en el CSV
            new_paper_links = []
            for link in visible_paper_links:
                p_id = extract_paper_id(link)
                canonical = canonical_paper_url(link)
                dedupe_key = str(p_id) if p_id else canonical
                if dedupe_key not in self.record_keys:
                    new_paper_links.append(link)
            
            if self.max_papers_per_page is not None:
                page_paper_links = new_paper_links[: self.max_papers_per_page]
            else:
                page_paper_links = new_paper_links
            self._record_discovered_papers(page_paper_links)

            if total_pages is None:
                total_pages = max(current_page, int(listing_data.get("total_pages", 1) or 1))
                planned_pages = total_pages
                if self.max_category_pages is not None:
                    planned_pages = min(total_pages, self.max_category_pages)
                self.logger.info(
                    "Categoria %s: esta categoria tiene %s paginas de papers. En este run voy a mirar %s paginas y sacar hasta %s papers por cada pagina.",
                    category_slug,
                    total_pages,
                    planned_pages,
                    self.max_papers_per_page if self.max_papers_per_page is not None else "todos",
                )

            new_papers_on_page = 0
            for paper_link in page_paper_links:
                canonical = canonical_paper_url(paper_link)
                if canonical in staged_paper_seen or canonical in self.visited_urls or canonical in self.failed_urls:
                    continue
                staged_paper_seen.add(canonical)
                staged_paper_queue.append(canonical)
                new_papers_on_page += 1

            pages_swept += 1
            self.logger.info(
                "Categoria %s: pagina %s/%s barrida, %s papers visibles, %s papers nuevos guardados para el detalle. Sigo con la siguiente.",
                category_slug,
                current_page,
                total_pages,
                len(visible_paper_links),
                new_papers_on_page,
            )
            current_page += 1

        completed_full_sweep = True
        self.processed_network_roots.add(network_root)

        self.logger.info(
            "Categoria %s: ya he terminado el barrido de %s paginas y tengo %s papers pendientes. Ahora entro paper a paper.",
            category_slug,
            pages_swept,
            len(staged_paper_queue),
        )

        while staged_paper_queue:
            paper_url = staged_paper_queue.popleft()

            # Añadido para el control de duplicados al re-ejecutar
            p_id = extract_paper_id(paper_url)
            
            # ¿Ya lo tenemos?
            if p_id and str(p_id) in self.record_keys:
                self.logger.info("Paper %s ya existe en el CSV. Procediendo a la siguiente llamada.", p_id)
                continue

            if self.max_pages is not None and len(self.attempted_urls) >= self.max_pages:
                self.logger.warning(
                    "Categoria %s: me he quedado sin margen de URLs cuando ya estaba entrando paper a paper.",
                    category_slug,
                )
                return

            if paper_url in self.visited_urls or paper_url in self.failed_urls or paper_url in self.attempted_urls:
                continue

            category_paper_attempt_index += 1
            self.attempted_urls.add(paper_url)
            self.logger.info(
                "Categoria %s: entrando en el paper %s/%s: %s",
                category_slug,
                category_paper_attempt_index,
                len(staged_paper_seen),
                paper_url,
            )

            fetched = self.fetch_page(paper_url)
            if fetched is None:
                self.failed_urls.add(paper_url)
                self.blocked_paper_urls.add(canonical_paper_url(paper_url))
                self.logger.warning("Categoria %s: esta ficha se queda fuera tras varios fallos: %s", category_slug, paper_url)
                continue

            normalized_final = normalize_url(fetched.url, fetched.url) or fetched.url
            normalized_final = canonical_paper_url(normalized_final)
            self.visited_urls.add(normalized_final)

            record = parse_paper_page(fetched.html, normalized_final)
            if record:
                record["category"] = category_slug  # <--- Guardamos el "Área" aquí
                if self._store_record(record):
                    category_papers_saved += 1
                    self.logger.info(
                        "Categoria %s: he sacado el paper %s: %s",
                        category_slug,
                        category_papers_saved,
                        clean_whitespace(record.get("title", ""))[:120],
                    )

        if category_papers_saved > 0 and self.output_file is not None:
            self.save_records(self.output_file)
            self.logger.info(
                "Categoria %s: antes de saltar a la siguiente, ya he dejado guardados %s papers de esta categoria en %s.",
                category_slug,
                category_papers_saved,
                self.output_file,
            )

        if completed_full_sweep and not staged_paper_seen:
            self.logger.info("Categoria %s: no he encontrado papers en el wrapper de esta categoria.", category_slug)

    def summary(self) -> dict[str, int]:
        """Devuelve un resumen compacto del run."""
        return {
            "pages_attempted": len(self.attempted_urls),
            "pages_visited": len(self.visited_urls),
            "categories_discovered": len(self.discovered_network_urls),
            "papers_collected": len(self.records),
            "papers_discovered": len(self.discovered_paper_urls),
            "paper_pages_blocked": len(self.blocked_paper_urls),
            "failed_urls": len(self.failed_urls),
        }

    def _store_record(self, record: dict[str, str]) -> bool:
        """Guarda un registro si no estaba ya duplicado."""
        paper_id = clean_whitespace(record.get("paper_id"))
        canonical_url = canonical_paper_url(record.get("ssrn_url", ""))
        dedupe_key = paper_id or canonical_url
        if not dedupe_key or dedupe_key in self.record_keys:
            return False
        record["ssrn_url"] = canonical_url
        record["scraped_at"] = getattr(self, "session_timestamp", "")
        self.record_keys.add(dedupe_key)
        self.records.append(record)
        if self.autosave_on_record and self.output_file is not None:
            self.save_records(self.output_file, incremental=True)
        return True

    def _bootstrap_display_journal_browse(
        self,
        seed_url: str,
        paper_queue: deque[str],
        listing_queue: deque[str],
        target_pages: str | int,
    ) -> bool:
        """Abre primero todo el arbol grande y guarda sus enlaces antes de recorrer nada."""
        normalized_seed = normalize_url(seed_url, seed_url) or seed_url
        if normalized_seed in self.visited_urls or normalized_seed in self.failed_urls or normalized_seed in self.attempted_urls:
            return True
        if not self._can_fetch(normalized_seed):
            self.logger.info("La semilla principal se salta porque robots.txt no la deja: %s", normalized_seed)
            return False

        self.attempted_urls.add(normalized_seed)
        self.logger.info(
            "Fase inicial %s/%s: despliego el arbol principal y guardo todos los enlaces antes de recorrerlos: %s",
            len(self.attempted_urls),
            target_pages,
            normalized_seed,
        )

        fetched = self.fetch_page(normalized_seed)
        if fetched is None:
            self.failed_urls.add(normalized_seed)
            self.logger.warning("No pude preparar la semilla principal de browse: %s", normalized_seed)
            return False

        normalized_final = normalize_url(fetched.url, fetched.url) or fetched.url
        self.visited_urls.add(normalized_final)

        discovered = parse_listing_page(fetched.html, normalized_final)
        self._record_discovered_papers(discovered["paper_links"])
        for paper_link in discovered["paper_links"]:
            self._queue_link(paper_queue, paper_link)
        for listing_link in discovered["listing_links"]:
            self._queue_link(listing_queue, listing_link)

        self.logger.info(
            "Fase inicial completada: %s links de paper y %s links de navegacion guardados desde el arbol principal.",
            len(discovered["paper_links"]),
            len(discovered["listing_links"]),
        )
        return True

    def _bootstrap_sidebar_seed(
        self,
        seed_url: str,
        network_queue: deque[str],
        paper_queue: deque[str],
        target_pages: str | int,
    ) -> bool:
        """Usa una categoria semilla para descubrir todo el menu lateral y su paginacion."""
        normalized_seed = normalize_url(seed_url, seed_url) or seed_url
        if is_network_base_url(normalized_seed):
            normalized_seed = build_network_page_url(normalized_seed, page=1, sort=0)

        if normalized_seed in self.visited_urls or normalized_seed in self.failed_urls or normalized_seed in self.attempted_urls:
            return True
        if not self._can_fetch(normalized_seed):
            self.logger.info("La semilla lateral se salta porque robots.txt no la deja: %s", normalized_seed)
            return False

        self.attempted_urls.add(normalized_seed)
        self.logger.info(
            "Fase inicial %s/%s: leo el menu lateral y la primera categoria semilla: %s",
            len(self.attempted_urls),
            target_pages,
            normalized_seed,
        )

        fetched = self.fetch_page(normalized_seed)
        if fetched is None:
            self.failed_urls.add(normalized_seed)
            self.logger.warning("No pude preparar la semilla lateral: %s", normalized_seed)
            return False

        normalized_final = normalize_url(fetched.url, fetched.url) or fetched.url
        if is_network_base_url(normalized_final):
            normalized_final = build_network_page_url(
                normalized_final,
                page=self._network_page_number(normalized_final),
                sort=0,
            )
        self.visited_urls.add(normalized_final)

        sidebar_links = parse_sidebar_network_links(fetched.html, normalized_final)
        self._record_discovered_networks(sidebar_links)
        for network_link in sidebar_links:
            self._queue_link(network_queue, network_link)

        if is_network_base_url(normalized_final):
            self._process_network_listing(fetched.html, normalized_final, network_queue, paper_queue)
        else:
            discovered = parse_listing_page(fetched.html, normalized_final)
            self._record_discovered_papers(discovered["paper_links"])
            for paper_link in discovered["paper_links"]:
                self._queue_link(paper_queue, paper_link)

        self.logger.info(
            "Fase inicial completada: %s categorias del lateral guardadas y %s papers descubiertos en la categoria semilla.",
            len(sidebar_links),
            len(self.discovered_paper_urls),
        )
        return True

    def crawl(self, seed_urls: Optional[list[str]] = None) -> list[dict[str, str]]:
        """Recorre SSRN por categorias y separa bien barrido de paginas y detalle."""
        network_queue: deque[str] = deque()
        target_pages = self.max_pages if self.max_pages is not None else "sin limite"
        seeds = seed_urls or self.DEFAULT_SEED_URLS

        self.logger.info(
            "Config debug activa: paginas por categoria=%s, papers por pagina=%s, limite global de URLs=%s.",
            self.max_category_pages if self.max_category_pages is not None else "sin limite",
            self.max_papers_per_page if self.max_papers_per_page is not None else "sin limite",
            target_pages,
        )

        for seed in seeds:
            self._queue_link(network_queue, seed)

        while network_queue and (self.max_pages is None or len(self.attempted_urls) < self.max_pages):
            current_url = network_queue.popleft()
            self.queued_urls.discard(current_url)
            if current_url in self.visited_urls or current_url in self.failed_urls or current_url in self.attempted_urls:
                continue
            if is_network_base_url(current_url):
                self.logger.info(
                    "Voy con la categoria %s/%s: %s",
                    len(self.processed_network_roots) + 1,
                    target_pages,
                    current_url,
                )
                self._crawl_network_root(current_url, network_queue, target_pages)
            else:
                self.attempted_urls.add(current_url)
                self.logger.info(
                    "Voy con la URL auxiliar %s/%s: %s",
                    len(self.attempted_urls),
                    target_pages,
                    current_url,
                )

                fetched = self.fetch_page(current_url)
                if fetched is None:
                    self.failed_urls.add(current_url)
                    self.logger.warning("Esta URL auxiliar se queda fuera tras varios fallos: %s", current_url)
                    continue

                normalized_final = normalize_url(fetched.url, fetched.url) or fetched.url
                self.visited_urls.add(normalized_final)

                sidebar_links = parse_sidebar_network_links(fetched.html, normalized_final)
                self._record_discovered_networks(sidebar_links)
                for network_link in sidebar_links:
                    self._queue_link(network_queue, network_link)

            self.logger.info(
                "Progreso: %s URLs intentadas, %s paginas visitadas, %s categorias descubiertas, %s categorias completas, %s papers guardados, %s papers descubiertos, %s fichas bloqueadas, %s categorias en cola.",
                len(self.attempted_urls),
                len(self.visited_urls),
                len(self.discovered_network_urls),
                len(self.processed_network_roots),
                len(self.records),
                len(self.discovered_paper_urls),
                len(self.blocked_paper_urls),
                len(network_queue),
            )

        return self.records

    def save_records(self, output_file: Path, incremental: bool = False) -> Path:
        """Guarda el dataset en CSV sin duplicados."""
        ensure_parent_dir(output_file)

        if not self.records:
            summary = self.summary()
            output_state = "se ha dejado tal cual" if output_file.exists() else "no se ha llegado a escribir"
            self.logger.warning(
                "No se ha recopilado ningun paper. URLs intentadas=%s, paginas visitadas=%s, categorias descubiertas=%s, papers descubiertos=%s, fichas bloqueadas=%s. "
                "En este entorno SSRN esta ensenando enlaces pero bloqueando las fichas de detalle, asi que el CSV %s: %s",
                summary["pages_attempted"],
                summary["pages_visited"],
                summary["categories_discovered"],
                summary["papers_discovered"],
                summary["paper_pages_blocked"],
                output_state,
                output_file,
            )
            return output_file

        new_frame = pd.DataFrame(self.records, columns=self.OUTPUT_COLUMNS)
        if output_file.exists() and output_file.stat().st_size > 0:
            existing_frame = pd.read_csv(output_file)
            combined = pd.concat([existing_frame, new_frame], ignore_index=True)
        else:
            combined = new_frame

        if combined.empty:
            combined = pd.DataFrame(columns=self.OUTPUT_COLUMNS)

        for column in self.OUTPUT_COLUMNS:
            if column not in combined.columns:
                combined[column] = ""

        combined["paper_id"] = combined["paper_id"].fillna("").astype(str)
        combined["ssrn_url"] = combined["ssrn_url"].fillna("").astype(str).map(canonical_paper_url)
        combined["_dedupe_key"] = combined["paper_id"].where(combined["paper_id"] != "", combined["ssrn_url"])
        combined = combined.drop_duplicates(subset=["_dedupe_key"], keep="first")
        combined = combined[self.OUTPUT_COLUMNS]
        #combined.to_csv(output_file, index=False) #original
        combined.to_csv(
        output_file, 
        index=False, 
        sep=',',               # Usamos coma estándar
        quoting=csv.QUOTE_ALL,  # Ponemos comillas a todo para proteger el texto
        encoding='utf-8-sig'    # Compatibilidad total (Excel/Ubuntu)
        )

        if incremental:
            self.logger.info("Paper guardado al vuelo. El CSV lleva ahora %s papers unicos en %s", len(combined), output_file)
        else:
            self.logger.info("He guardado %s papers unicos en %s", len(combined), output_file)
        return output_file
