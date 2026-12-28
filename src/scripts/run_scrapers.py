"""
Corre todos los scrapers de punta a punta y deja la base lista para usar.

Uso:
    python -m src.scripts.run_scrapers                  # las tres tiendas + embeddings
    python -m src.scripts.run_scrapers --store coto     # solo una tienda
    python -m src.scripts.run_scrapers --skip-embeddings
    python -m src.scripts.run_scrapers --only-embeddings # sólo vectorizar
    python -m src.scripts.run_scrapers --prune-dry-run  # ver qué se borraría
    python -m src.scripts.run_scrapers --no-prune       # no borrar nada

Este es el CLI *interactivo*, para desarrollo. El camino desatendido (cron) es
`src/scripts/orchestrator.py`, que reusa los runners de este módulo y le agrega
logging a archivo, telemetría en Postgres, lockfile y timeout. La lógica de
recorrido vive acá y en un solo lugar: el orquestador no la duplica.

Al terminar cada tienda se borran sus filas obsoletas: las de productos que la
tienda ya no ofrece. Sin eso quedan para siempre con `in_stock = TRUE` y el
optimizador las sigue cotizando. Sólo se poda una tienda que terminó su recorrido
completo, y `SmartCartDB.prune_missing_store_products` aborta si el borrado se
lleva una fracción sospechosa del catálogo.

El paso de embeddings no es opcional en la práctica: los productos nuevos no
aparecen en GET /search hasta tener su name_embedding. Solo conviene saltearlo
si se van a correr las tiendas por separado y generar los embeddings al final,
para no cargar el modelo tres veces.

Requiere Postgres arriba (docker-compose up -d).
"""
import argparse
import logging
import sys
import time
from dataclasses import dataclass, field
from typing import Callable, Iterable

from src.database import SmartCartDB
from src.scrapers import scraper_coto
from src.scrapers.vtex_stores import VTEX_SCRAPERS
from src.shelves import STORE_IDS, keys_for_store

logger = logging.getLogger(__name__)

# Cuánto esperar antes de cada vuelta extra sobre las categorías que fallaron.
# `request_with_retry` ya insiste 3 veces en ~5 s, pero los 502 de Coto duran más
# que eso: entre el 19-nov y el 17-dic-2026, más de la mitad de las noches perdió de una a
# cinco categorías, distintas cada vez. La primera vuelta es para ese caso; la
# segunda, para una tienda caída un rato.
RETRY_WAITS_S = (60, 900)

# Fallas seguidas a partir de las cuales la caída es de la tienda entera. Sin este
# corte, el 20-dic-2026 el job de Coto gastó 2 h en timeouts, categoría por categoría.
OUTAGE_STREAK = 5


@dataclass
class StoreRunResult:
    """
    Lo que dejó el recorrido de una tienda.

    Existe porque el orquestador necesita distinguir tres desenlaces que la vieja
    tupla `(int, set)` no podía expresar: todo bien, algo se perdió pero el resto
    sirve, y no se pudo hacer nada. Sin esa distinción la telemetría sólo puede
    decir "corrió" o "explotó", que es justo lo que no ayuda a las 3 de la mañana.
    """
    store: str                              # "coto"
    store_id: str                           # "coto_online"
    items_scraped: int = 0                  # filas efectivamente persistidas
    seen_skus: set = field(default_factory=set)
    # Las claves de categoría cuyo barrido cerró bien. Es el ALCANCE del pruning:
    # sólo se borran filas cuya `source_category` está acá, así que una categoría
    # caída ya no le cuesta el pruning al resto de la tienda.
    ok_categories: set = field(default_factory=set)
    categories_total: int = 0
    categories_ok: int = 0
    categories_failed: int = 0
    # Las categorías que cerraron bien pero no trajeron NI UN producto. Cuentan
    # como OK —el barrido terminó, y podar dentro de ellas es correcto— pero se
    # cuentan aparte porque son la firma de una clave muerta, que es un fallo que
    # no levanta ninguna excepción. Ver `empty_categories` abajo.
    empty_categories: set = field(default_factory=set)
    # Las que tampoco trajeron nada pero la tienda sí publica productos ahí, todos
    # sin stock (helados de Carrefour, 28-dic-2026). No degradan el barrido.
    sold_out_categories: set = field(default_factory=set)
    errors: list = field(default_factory=list)

    @property
    def complete(self) -> bool:
        """
        Si el barrido cubrió TODAS las categorías.

        Ya NO es lo que habilita el pruning —eso ahora lo decide `ok_categories`,
        categoría por categoría—, pero sigue siendo lo que separa un barrido limpio
        de uno con pérdidas para la telemetría y el resumen.
        """
        return self.categories_total > 0 and self.categories_failed == 0

    @property
    def prune_scope(self) -> set | None:
        """
        El alcance que hay que pasarle a `prune_missing_store_products`.

        `None` (podar toda la tienda) cuando el barrido cubrió TODAS las
        categorías: ahí `seen_skus` sí es el universo completo de la tienda y vale
        el contrato original. Acotar igual sería peor, no más seguro — dejaría
        fuera para siempre a las filas cuya `source_category` es NULL (las
        anteriores a esa columna, y las de categorías que salieron de
        `src/shelves.py`), que ningún barrido va a volver a escribir justamente
        porque ya no se ofrecen. Medido tras un barrido completo de Carrefour:
        138 filas en esa situación.

        El set de categorías OK cuando el barrido fue parcial: ahí el universo
        completo sólo vale por categoría, y acotar es lo que permite podar igual
        en vez de dejar a la tienda entera sin podar por una sola caída.
        """
        return None if self.complete else self.ok_categories

    @property
    def categories_empty(self) -> int:
        return len(self.empty_categories)

    @property
    def first_error(self) -> str | None:
        return self.errors[0] if self.errors else None


def _run_store(
    db: SmartCartDB,
    store: str,
    store_id: str,
    label: str,
    categories: Iterable[str],
    scrape: Callable[[str], list],
    pause: float,
    is_sold_out: Callable[[str], bool] | None = None,
) -> StoreRunResult:
    """
    Recorre las categorías de una tienda y devuelve qué pasó con cada una.

    La caída de UNA categoría no aborta la tienda: se loguea, se cuenta como
    fallida y se sigue con la siguiente. Rescatar las categorías que sí anduvieron
    vale la pena, y ahora tampoco cuesta el pruning: `ok_categories` acumula sólo
    las que cerraron bien y el borrado se acota a ellas. Tolerar el fallo sin dejar
    que contamine la decisión de borrar, que es el punto, ya no obliga a apagar el
    pruning de la tienda entera.

    Las que fallan se reintentan al final, hasta `len(RETRY_WAITS_S)` vueltas más.
    `is_sold_out` contesta si una categoría vacía está agotada; sin él (Coto), toda
    categoría vacía es sospechosa.

    El set de SKUs se arma acá y no dentro de `save_store_products` porque sólo
    tiene sentido junto al alcance que lo acompaña: es el universo de lo que las
    categorías de `ok_categories` ofrecen hoy.
    """
    categories = list(categories)
    result = StoreRunResult(store=store, store_id=store_id, categories_total=len(categories))

    pending = categories
    failures: dict[str, str] = {}
    for wait in (0, *RETRY_WAITS_S):
        if not pending:
            break
        if wait:
            logger.warning("[%s] %d categoría(s) sin barrer: se reintentan en %d s.",
                           label, len(pending), wait)
            time.sleep(wait)
        failures = _sweep_round(db, result, label, pending, scrape, pause, is_sold_out)
        pending = list(failures)

    # Recién acá una categoría es fallida: antes tuvo sus vueltas para volver.
    result.categories_failed = len(failures)
    result.errors = list(failures.values())
    return result


def _sweep_round(
    db: SmartCartDB,
    result: StoreRunResult,
    label: str,
    categories: list[str],
    scrape: Callable[[str], list],
    pause: float,
    is_sold_out: Callable[[str], bool] | None,
) -> dict[str, str]:
    """
    Una vuelta sobre `categories`. Acumula en `result` las que cerraron bien y
    devuelve `{categoría: error}` con las que no.

    Tras OUTAGE_STREAK fallas seguidas corta: la caída es de la tienda, no de una
    categoría, y seguir pidiendo sólo suma timeouts. Las que no llegó a intentar
    vuelven también como fallidas, para que la próxima vuelta las tome.
    """
    failures: dict[str, str] = {}
    streak = 0

    for index, category in enumerate(categories):
        logger.info("[%s] categoría '%s'", label, category)
        try:
            products = scrape(category)

            if products:
                saved = db.save_store_products(products, result.store_id)
                result.items_scraped += saved
                result.seen_skus.update(p["store_sku"] for p in products if p.get("store_sku"))
            elif is_sold_out is not None and is_sold_out(category):
                # La tienda publica productos acá y hoy no tiene ninguno en stock:
                # la clave está viva y no hay nada que arreglar.
                result.sold_out_categories.add(category)
                logger.info("[%s] categoría '%s' agotada: publica productos, ninguno con stock.",
                            label, category)
            else:
                # No es un error: la categoría contestó bien y está vacía. Pero
                # es TAMBIÉN lo que se ve cuando la tienda renombró el slug y la
                # clave vieja quedó viva sin productos, que es como dos góndolas
                # de Día estuvieron vacías durante semanas con el barrido en
                # verde. Se cuenta aparte para que el orquestador pueda marcar la
                # tienda PARTIAL en vez de dejarlo en un WARNING que nadie lee.
                result.empty_categories.add(category)
                logger.warning("[%s] categoría '%s' no devolvió productos.", label, category)

            result.categories_ok += 1
            result.ok_categories.add(category)
            streak = 0
        except Exception as exc:
            # Un 500 de la tienda, un hash de persisted query rotado o Postgres
            # caído a mitad del barrido. Ninguno de los tres justifica perder las
            # categorías que ya entraron.
            failures[category] = f"{category}: {type(exc).__name__}: {exc}"
            streak += 1
            logger.exception("[%s] falló la categoría '%s'.", label, category)

        time.sleep(pause)

        if streak == OUTAGE_STREAK:
            untried = categories[index + 1:]
            failures.update({
                c: f"{c}: sin intentar, la tienda no responde" for c in untried
            })
            logger.error("[%s] %d fallas seguidas: la tienda no responde, se corta la "
                         "vuelta con %d categoría(s) sin intentar.",
                         label, streak, len(untried))
            break

    return failures


def run_coto(db: SmartCartDB) -> StoreRunResult:
    scraper = scraper_coto.CotoScraper()
    return _run_store(db, "coto", STORE_IDS["coto"], "COTO", scraper_coto.MVP_CATEGORIES,
                      scraper.scrape_category, 2.0)


# Las tiendas VTEX comparten scraper (src/scrapers/vtex.py), así que también
# comparten runner.
def _vtex_runner(scraper_cls) -> Callable[[SmartCartDB], StoreRunResult]:
    def run(db: SmartCartDB) -> StoreRunResult:
        key = scraper_cls.STORE_KEY
        scraper = scraper_cls()
        return _run_store(db, key, STORE_IDS[key], scraper_cls.LABEL, keys_for_store(key),
                          scraper.scrape_entire_category, 3.5,
                          is_sold_out=scraper.category_is_sold_out)
    return run


# A nivel módulo y no dentro de main(): el orquestador lo importa para armar su
# propio bucle con telemetría en vez de re-declarar la lista de tiendas. Sumar una
# tienda es una entrada acá, no dos listas que se desincronizan.
STORE_RUNNERS: dict[str, tuple[Callable[[SmartCartDB], StoreRunResult], str]] = {
    "coto": (run_coto, STORE_IDS["coto"]),
    **{cls.STORE_KEY: (_vtex_runner(cls), STORE_IDS[cls.STORE_KEY]) for cls in VTEX_SCRAPERS.values()},
}


def build_arg_parser(description: str = "Corre los scrapers de SmartCart.") -> argparse.ArgumentParser:
    """Los flags que comparten este CLI y el orquestador, definidos una sola vez."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument(
        "--store",
        choices=[*STORE_RUNNERS, "all"],
        default="all",
        help="Qué tienda scrapear (default: all).",
    )
    # Los dos son la misma decisión vista desde los dos lados, así que se
    # excluyen entre sí: pedir ambos es una línea de comando que no quiere decir
    # nada, y argparse lo rechaza con un mensaje en vez de elegir uno en silencio.
    embeddings = parser.add_mutually_exclusive_group()
    embeddings.add_argument(
        "--skip-embeddings",
        action="store_true",
        help="No regenerar embeddings al terminar.",
    )
    embeddings.add_argument(
        "--only-embeddings",
        action="store_true",
        help="Regenerar embeddings y nada más: no se barre ninguna tienda.",
    )
    parser.add_argument(
        "--no-prune",
        action="store_true",
        help="No borrar las filas de productos que la tienda ya no ofrece.",
    )
    parser.add_argument(
        "--prune-dry-run",
        action="store_true",
        help="Informar cuántas filas obsoletas se borrarían, sin borrarlas.",
    )
    return parser


def main():
    # El scrapeo tarda varios minutos; sin esto Python bufferea la salida al
    # redirigirla a un archivo o un pipe y no se ve el progreso hasta el final.
    sys.stdout.reconfigure(line_buffering=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    args = build_arg_parser().parse_args()

    db = SmartCartDB()
    selected = [] if args.only_embeddings else (
        list(STORE_RUNNERS) if args.store == "all" else [args.store]
    )

    started = time.time()
    results: dict[str, StoreRunResult | None] = {}
    pruned: dict[str, dict] = {}

    for store in selected:
        runner, store_id = STORE_RUNNERS[store]
        try:
            result = results[store] = runner(db)
        except Exception:
            # `_run_store` ya tolera el fallo de una categoría, así que llegar acá
            # significa algo estructural (construir el scraper, por ejemplo).
            logger.exception("Falló el scrapeo de '%s'.", store)
            results[store] = None
            continue

        if args.no_prune:
            continue
        if not result.ok_categories:
            logger.warning("Pruning de '%s' omitido: ninguna categoría terminó su barrido.",
                           store)
            continue
        if not result.complete:
            logger.warning(
                "Pruning de '%s' acotado a %d/%d categorías: las que fallaron quedan "
                "fuera del borrado.",
                store, result.categories_ok, result.categories_total,
            )

        pruned[store] = db.prune_missing_store_products(
            result.store_id, result.seen_skus, dry_run=args.prune_dry_run,
            categories=result.prune_scope,
        )

    if not args.skip_embeddings:
        try:
            # Import diferido: carga sentence-transformers, que es lento.
            from src.embeddings import EmbeddingPipeline

            EmbeddingPipeline().generate_and_save_embeddings()
        except Exception:
            logger.exception("Falló la generación de embeddings.")

    print("\n" + "=" * 60)
    print("RESUMEN")
    print("=" * 60)
    for store, result in results.items():
        if result is None:
            linea = f"  {store:10} -> FALLÓ"
        else:
            linea = f"  {store:10} -> {result.items_scraped} productos"
            if result.categories_failed:
                linea += f"  | {result.categories_failed}/{result.categories_total} categorías fallidas"
            if result.empty_categories:
                linea += f"  | SIN PRODUCTOS: {', '.join(sorted(result.empty_categories))}"
        p = pruned.get(store)
        if p:
            if p["skipped"]:
                linea += f"  | pruning OMITIDO ({p['reason']})"
            else:
                linea += f"  | -{p['deleted']} obsoletas, -{p['orphans']} sin ofertas"
                if result.prune_scope is not None:
                    linea += f" (acotado a {len(result.prune_scope)} categorías)"
        print(linea)
    print(f"  tiempo -> {time.time() - started:.0f}s")
    print("=" * 60)

    # Exit code distinto de 0 si alguna tienda falló entera o en parte, para que
    # sirva en CI. El orquestador tiene su propia tabla de exit codes, más fina.
    fallo = any(r is None or r.categories_failed or r.empty_categories
                for r in results.values())
    return 1 if fallo else 0


if __name__ == "__main__":
    raise SystemExit(main())
