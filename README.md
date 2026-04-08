# Scraper de SSRN

## Descripción general

Desarrolladores: Alejandro Dapena Sanz y Alejandro Pelegero Navarro.
Este proyecto implementa un scraper modular en Python orientado a la extracción responsable de metadatos académicos desde SSRN. El sistema recorre páginas públicas del sitio, descubre enlaces de forma dinámica, identifica fichas de documentos y persiste los resultados en formato CSV.

**Compatibilidad:** Este scraper ha sido probado tanto en entornos **Windows** como **Ubuntu (Linux)**, aunque no está dockerizado.

## Datos extraídos
Los datos pueden encontrarse en Zenodo mediante el siguiente DOI: https://zenodo.org/records/19475649

Para cada documento identificado, el scraper recupera los siguientes campos, reflejados en el CSV final:
- `category` (Área o red de SSRN)
- `title` (Título)
- `authors` (Autores)
- `abstract` (Resumen)
- `publication_date` (Fecha de publicación normalizada)
- `keywords` (Palabras clave)
- `ssrn_url` (URL canónica de SSRN)
- `paper_id` (Identificador del paper)
- `networks` (Redes y eJournals asociados)
- `scraped_at` (Marca temporal de la sesión de extracción)

## Estructura del proyecto

```text
project-root/
|-- source/
|   |-- main.py
|   |-- scraper.py
|   |-- parser.py
|   `-- utils.py
|-- dataset/
|   `-- ssrn_papers_normalizado_final.csv
|-- config.json           <-- Archivo central de configuración
|-- requirements.txt
`-- README.md
```

## Dependencias

La instalación recomendada es la siguiente:

```bash
python -m pip install -r requirements.txt
```

Las dependencias incluidas son: `requests`, `beautifulsoup4`, `pandas` y `selenium`.

---

## Configuración y Parámetros

La ejecución del scraper está gobernada por una jerarquía estricta. Si un parámetro se define en varios sitios, el orden de prioridad es: **Consola (CLI) > `config.json` > Valores Base por defecto**.

### Parámetros Principales (`config.json` y Consola)

#### 1. Gestión de Datos y Sobrescritura (CRÍTICO)
Por defecto, el scraper es **incremental**: añade datos al CSV existente para reanudar el trabajo tras caídas o bloqueos y evitar duplicados.
* **`--reset-dataset`** *(Solo Consola)*: **Flag destructivo**. Purga el histórico existente en el archivo CSV y empieza de cero. Es vital usarlo si cambias la estructura de columnas o si deseas un dataset completamente limpio.
* **`output_file`** *(JSON/Consola)*: Ruta del CSV resultante (ej. `dataset/ssrn_papers_normalizado_final.csv`). Permite mantener múltiples datasets paralelos.

#### 2. Selección de Objetivo
* **`selected_networks`** *(JSON)*: Lista de áreas de SSRN a rascar (ej. `["arn", "cjrn", "compscirn"]`). Acepta el valor `["all"]` para desplegar el árbol maestro y recorrer todas las categorías. La información relativa a estos códigos para cada area puede encontrarse en Listado.md

* **`--seed-url`** *(Consola)*: Permite inyectar una o varias URLs específicas saltándose el JSON. Ideal para pruebas rápidas o un journal hiper-específico.

#### 3. Límites de Ejecución (Paginación)
*(Nota: En todos estos parámetros, el valor `0` equivale a "sin límite")*
* **`max_pages`**: Límite global de peticiones HTTP. Cortafuegos general para evitar bucles.
* **`max_category_pages`**: Páginas a barrer *por categoría* (útil para muestreos rápidos).
* **`max_papers_per_page`**: Límite de papers extraídos por cada página de listado.

#### 4. Comportamiento del Navegador y Evasión
* **`browser_mode`** (`auto`, `requests`, `selenium`): `requests` es rápido pero bloqueable; `selenium` es más lento pero evade protecciones.
* **`headless` / `--headful`**: Define si el navegador opera en segundo plano (`true`/`--headless`) o de forma visible (`false`/`--headful`). `headless` es obligatorio para servidores (Ubuntu/AWS), mientras que el modo visible es útil para auditar bloqueos.
* **`manual_challenge`** *(JSON/Consola)*: Si está activo y se usa navegador visible, el scraper pausará al detectar Cloudflare y pedirá resolución manual por consola en lugar de abortar.
* **`--debugger-address`** *(Consola)*: Permite conectar el scraper a un navegador previamente abierto (ej. `127.0.0.1:9222`) para heredar cookies de una sesión logueada y saltar paywalls (No ha sido necesario).
* **`browser_path`** *(JSON)*: Ruta absoluta al ejecutable del navegador, útil para forzar binarios portables si el sistema base falla.

#### 5. Control de Flujo
* **`--no-debug-prompt`** *(Consola)*: Desactiva las preguntas interactivas al iniciar. Obligatorio para *cronjobs* o ejecuciones desatendidas.

---

## Ejecución

### Ejecución basada en `config.json`
Simplemente lanza el script principal. Leerá automáticamente tus redes, límites y preferencias desde el `config.json`.
```bash
python source/main.py
```

### Ejecución limpiando el histórico (Reset)
Si necesitas empezar de cero y borrar lo rascado anteriormente en el archivo destino:
```bash
python source/main.py --reset-dataset
```

### Ejecución desatendida (Ideal para Servidores Ubuntu/Cronjobs)
Usa modo headless y desactiva los prompts interactivos:
```bash
python source/main.py --headless --no-debug-prompt
```

### Navegador manual con depuración remota
En caso de problemas irresolubles con Cloudflare, es posible abrir Microsoft Edge/Chrome manualmente con un perfil temporal:
```bash
# Ejemplo en Windows:
& "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" --remote-debugging-port=9222 --user-data-dir="$env:TEMP\ssrn_edge_debug"
```
Resuelve el desafío antibot manualmente y luego lanza el scraper apuntando a esa sesión:
```bash
python source/main.py --browser-mode selenium --debugger-address 127.0.0.1:9222 --max-pages 10
```

---

## Comportamiento frente a bloqueos (Cloudflare)

En la fecha de verificación de este proyecto, SSRN presenta con frecuencia un challenge gestionado por Cloudflare. Por este motivo:
- `requests` se utiliza como cliente principal por defecto.
- `selenium` actúa como respaldo.

Cuando se ejecuta en modo visible (`--headful`), el programa intentará esperar automáticamente 10 segundos. Si utilizas el flag `--manual-challenge`, el sistema pausará y te pedirá confirmación por consola cuando hayas resuelto visualmente el captcha.

Si el scraper descubre enlaces a papers pero no consigue abrir sus fichas de detalle tras varios reintentos, dará prioridad a rascar nuevas URLs, dejará el CSV sin cambios por esos registros fallidos, y devolverá un código de salida `2` al finalizar para facilitar la detección de bloqueos en procesos automatizados.

## Consideraciones éticas y técnicas

- Respeta `robots.txt` para evitar rutas no pertinentes.
- Este proyecto no utiliza ninguna API oficial de SSRN.
- El objetivo es la recopilación de metadatos desde páginas públicas.
- El script contiene configuraciones integradas (`sleep_with_jitter`) para no incrementar la concurrencia ni reducir artificialmente el intervalo entre peticiones. Respeta estos límites.
- Si SSRN bloquea sistemáticamente las fichas de detalle en un entorno concreto, debe asumirse ese límite (o usar `--debugger-address` de forma legal) y replantear la ejecución.