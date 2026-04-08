"""Punto de entrada del scraper de SSRN."""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path
from datetime import datetime, timezone

from scraper import SSRNScraper
from utils import configure_logging

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT_FILE = PROJECT_ROOT / "dataset" / "ssrn_papers.csv"
DEFAULT_CONFIG_FILE = PROJECT_ROOT / "config.json"

BASE_CONFIG = {
    "max_pages": 0,
    "max_category_pages": 0,
    "max_papers_per_page": 0,
    "browser_mode": "selenium",
    "headless": False,  # navegador será visible (headful)
    "manual_challenge": False,
    "autosave_on_record": True,
    "browser_path": None,
    "browser_name": "custom_browser",
    "selected_networks": [],
    "output_file": "dataset/ssrn_papers.csv", # Ruta predeterminada relativa a la raíz
    "debugger_address": ""
}

def reset_output_dataset(output_file: Path) -> None:
    """Reinicia el CSV con solo la cabecera antes de empezar un run nuevo."""
    output_file.parent.mkdir(parents=True, exist_ok=True)
    with output_file.open("w", newline="", encoding="utf-8") as csv_file:
        writer = csv.writer(csv_file)
        writer.writerow(SSRNScraper.OUTPUT_COLUMNS)


def _prompt_optional_limit(question: str, current_value: int) -> int:
    """Pregunta un limite por consola y deja 0 como sin limite."""
    while True:
        current_label = "sin limite" if current_value <= 0 else str(current_value)
        raw_value = input(f"{question} [actual: {current_label}, 0 = sin limite]: ").strip()
        if raw_value == "":
            return current_value
        try:
            parsed = int(raw_value)
        except ValueError:
            print("Mete un numero entero, porfa.")
            continue
        if parsed < 0:
            print("No me pongas negativos, usa 0 si lo quieres sin limite.")
            continue
        return parsed


def resolve_debug_limits(
    max_category_pages: int,
    max_papers_per_page: int,
    prompt_enabled: bool,
) -> tuple[int, int]:
    """Deja elegir limites de depuracion al arrancar si hay consola interactiva."""
    if not prompt_enabled or not sys.stdin or not sys.stdin.isatty():
        return max_category_pages, max_papers_per_page

    try:
        choice = input(
            "Modo debug: quieres elegir ahora cuantas paginas por categoria mirar y cuantos papers por pagina guardar? [s/N]: "
        ).strip().lower()
    except EOFError:
        return max_category_pages, max_papers_per_page

    if choice not in {"s", "si", "y", "yes"}:
        return max_category_pages, max_papers_per_page

    selected_pages = _prompt_optional_limit(
        "Cuantas paginas quieres mirar por cada categoria",
        max_category_pages,
    )
    selected_papers = _prompt_optional_limit(
        "Cuantos papers quieres sacar de cada pagina de cada categoria",
        max_papers_per_page,
    )
    print(
        "Vale, tiro con "
        f"{selected_pages or 'sin limite'} paginas por cada categoria y "
        f"{selected_papers or 'sin limite'} papers por cada una de esas paginas."
    )
    return selected_pages, selected_papers


def build_argument_parser() -> argparse.ArgumentParser:
    """Monta la CLI con las opciones del scraper respetando la jerarquía de configuración."""
    parser = argparse.ArgumentParser(
        description="Extrae metadatos de papers de SSRN de forma prudente y respetando robots.txt."
    )

    # ==========================================
    # PARÁMETROS OPERATIVOS (Siempre tienen default)
    # ==========================================
    parser.add_argument(
        "--config",
        type=str,
        default=str(DEFAULT_CONFIG_FILE),
        help="Ruta al archivo de configuración JSON.",
    )
    parser.add_argument(
        "--no-debug-prompt",
        action="store_true",
        help="No pregunta por consola los limites de depuracion al arrancar.",
    )
    parser.add_argument(
        "--reset-dataset",
        action="store_true",
        help="Sobrescribe el CSV existente borrando todo el progreso anterior. Útil al cambiar columnas.",
    )

    parser.add_argument(
        "--max-pages",
        type=int,
        default=argparse.SUPPRESS,
        help="Numero maximo de URLs que se van a intentar visitar. Usa 0 para ir sin limite.",
    )
    parser.add_argument(
        "--output-file",
        type=str,
        default=argparse.SUPPRESS,
        help="Ruta (relativa al proyecto) del CSV donde se guardaran los registros recopilados.",
    )
    parser.add_argument(
        "--browser-mode",
        choices=("auto", "requests", "selenium"),
        default=argparse.SUPPRESS,
        help="Fuerza requests, fuerza Selenium o deja que el scraper cambie solo.",
    )
    
    visibility_group = parser.add_mutually_exclusive_group()
    visibility_group.add_argument(
        "--headful",
        dest="headless", # Se guarda internamente como headless=False
        action="store_false",
        default=argparse.SUPPRESS,
        help="Usa navegador visible. Este es el comportamiento por defecto.",
    )
    visibility_group.add_argument(
        "--headless",
        dest="headless",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Fuerza navegador sin ventana.",
    )
    
    parser.add_argument(
        "--debugger-address",
        default=argparse.SUPPRESS,
        help="Direccion host:puerto de un navegador que hayas abierto tu con depuracion remota.",
    )
    parser.add_argument(
        "--seed-url",
        action="append",
        default=argparse.SUPPRESS,
        help="Semilla inicial personalizada. Puedes repetir el flag varias veces.",
    )
    parser.add_argument(
        "--max-category-pages",
        type=int,
        default=argparse.SUPPRESS,
        help="Numero maximo de paginas que se barren dentro de cada categoria. Usa 0 para ir sin limite.",
    )
    parser.add_argument(
        "--max-papers-per-page",
        type=int,
        default=argparse.SUPPRESS,
        help="Numero maximo de papers que se guardan por cada pagina de categoria antes de entrar al detalle.",
    )
    parser.add_argument(
        "--manual-challenge",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Si Cloudflare no se va solo, deja intervenir por consola en vez de saltar la URL.",
    )
    
    return parser


def main() -> int:
    """Lanza el scraper y devuelve un codigo de salida util para automatizaciones."""
    configure_logging()
    args = build_argument_parser().parse_args()
    
    print(f"\n[DEBUG] Directorio actual de ejecución: {Path.cwd()}")
    config_path = Path(args.config)
    print(f"[DEBUG] Buscando archivo de configuración en: {config_path.resolve()}")
    print(f"[DEBUG] ¿Existe el archivo?: {config_path.exists()}\n")

    
    # Capa 1: Base
    final_config = BASE_CONFIG.copy()

    # Capa 2: JSON
    if config_path.exists():
        with open(config_path, "r", encoding="utf-8") as f:
            json_data = json.load(f)
            print(f"[DEBUG] Contenido cargado del JSON: {json_data}")
            # Solo actualizamos las claves que nuestro script espera
            for key, value in json_data.items():
                if key in final_config:
                    final_config[key] = value

    # Capa 3: Consola 
    args_dict = vars(args)
    for key, value in args_dict.items():
        # Ignoramos parámetros de operación de main.py y semilla (se procesa abajo)
        if key not in ["config", "reset_dataset", "no_debug_prompt", "seed_url"]:
            final_config[key] = value

    #print(f"[DEBUG] Valores tras resolución final (Base -> JSON -> Consola):")
    print(f"        max_pages: {final_config['max_pages']}")
    print(f"        max_category_pages: {final_config['max_category_pages']}")
    print(f"        max_papers_per_page: {final_config['max_papers_per_page']}\n")

    # Anclaje estricto a la raíz del proyecto
    output_path = PROJECT_ROOT / final_config["output_file"]
    
    seed_urls = getattr(args, 'seed_url', None)
    if not seed_urls:
        networks = final_config.get("selected_networks", [])
        if "all" in [n.lower() for n in networks]:
            print("[INFO] Modo 'all' detectado. Iniciando barrido global desde la raíz de SSRN...")
            seed_urls = ["https://papers.ssrn.com/sol3/DisplayJournalBrowse.cfm"]
        elif networks:
            seed_urls = [f"https://www.ssrn.com/index.cfm/en/{net}/" for net in networks]
    
    session_timestamp = datetime.now(timezone.utc).isoformat(timespec='seconds')
    print(f"[INFO] Sello de sesión UTC generado para este lote: {session_timestamp}")

    if args.reset_dataset:
        print("[INFO] Flag --reset-dataset detectado. Borrando CSV histórico...")
        reset_output_dataset(output_path)
    else:
        print("[INFO] Modo incremental activo. Se continuará añadiendo al CSV si existe.")

    max_category_pages, max_papers_per_page = resolve_debug_limits(
        final_config["max_category_pages"],
        final_config["max_papers_per_page"],
        prompt_enabled=not args.no_debug_prompt,
    )

    #Ejecutamos script con los valores de configuración ya inyectados
    scraper = SSRNScraper(
        max_pages=final_config["max_pages"],
        max_category_pages=max_category_pages,
        max_papers_per_page=max_papers_per_page,
        output_file=output_path,
        browser_mode=final_config["browser_mode"],
        headless=final_config["headless"] and not bool(final_config.get("debugger_address")),
        manual_challenge=final_config["manual_challenge"],
        debugger_address=final_config.get("debugger_address") or None,
        auto_launch_browser=not final_config["headless"] and not bool(final_config.get("debugger_address")),
        browser_path=final_config.get("browser_path"),
        browser_name=final_config.get("browser_name", "custom_browser"),
        session_timestamp=session_timestamp
    )

    try:
        scraper.crawl(seed_urls=seed_urls)
        summary = scraper.summary()
        scraper.save_records(scraper.output_file)
    finally:
        scraper.close()

    if summary["papers_collected"] == 0 and summary["papers_discovered"] > 0:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
