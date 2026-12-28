"""
La segunda vuelta de `_run_store` y la diferencia entre "agotada" y "clave muerta".

Entre el 19-nov y el 28-dic-2026 casi todas las noches en rojo fueron una o dos
categorías de Coto con un 502 que duró más que los tres intentos seguidos de
`request_with_retry`. Python puro: ni red, ni Postgres, ni esperas reales.
"""
import pytest

from src.scripts import orchestrator, run_scrapers


class _FakeDB:
    def save_store_products(self, products, store_id):
        return len(products)


@pytest.fixture
def esperas(monkeypatch):
    """Las pausas pedidas, sin dormirlas."""
    pedidas = []
    monkeypatch.setattr("time.sleep", pedidas.append)
    return pedidas


def _barrer(categorias, scrape, **kwargs):
    return run_scrapers._run_store(
        _FakeDB(), "coto", "coto_online", "COTO", categorias, scrape, pause=0, **kwargs)


def _estado(resultado):
    return orchestrator._classify_store(resultado, None)


def test_categoria_que_se_recupera_en_la_segunda_vuelta_no_cuenta_como_fallida(esperas):
    # preparar
    intentos = []

    def scrape(categoria):
        intentos.append(categoria)
        if categoria == "b" and intentos.count("b") == 1:
            raise RuntimeError("HTTP 502")
        return [{"store_sku": f"sku-{categoria}"}]

    # ejecutar
    resultado = _barrer(["a", "b", "c"], scrape)

    # verificar
    assert intentos == ["a", "b", "c", "b"]
    assert _estado(resultado) == "SUCCESS"
    assert resultado.categories_ok == 3
    assert resultado.errors == []
    assert resultado.seen_skus == {"sku-a", "sku-b", "sku-c"}
    assert resultado.prune_scope is None


def test_categoria_que_nunca_se_recupera_cuenta_una_sola_vez_y_queda_fuera_de_la_poda(esperas):
    def scrape(categoria):
        if categoria == "rota":
            raise RuntimeError("HTTP 502")
        return [{"store_sku": f"sku-{categoria}"}]

    resultado = _barrer(["a", "rota", "c"], scrape)

    assert _estado(resultado) == "PARTIAL"
    assert resultado.categories_failed == 1
    assert len(resultado.errors) == 1 and "HTTP 502" in resultado.errors[0]
    assert resultado.prune_scope == {"a", "c"}


def test_tienda_caida_no_se_recorre_entera(esperas):
    """El 20-dic-2026 Coto no contestó y el job gastó 2 h en timeouts."""
    intentos = []

    def scrape(categoria):
        intentos.append(categoria)
        raise RuntimeError("Connection refused")

    resultado = _barrer([f"cat{i}" for i in range(149)], scrape)

    assert len(intentos) <= 20
    assert _estado(resultado) == "FAILED"
    assert resultado.categories_failed == 149
    assert resultado.ok_categories == set()


def test_tienda_que_vuelve_despues_de_una_caida_se_barre_completa(esperas):
    caida = {"activa": True}

    def scrape(categoria):
        if caida["activa"] and not any(espera >= 60 for espera in esperas):
            raise RuntimeError("Connection refused")
        return [{"store_sku": f"sku-{categoria}"}]

    resultado = _barrer([f"cat{i}" for i in range(30)], scrape)

    assert _estado(resultado) == "SUCCESS"
    assert resultado.categories_ok == 30


def test_barrido_limpio_no_espera_de_mas(esperas):
    _barrer(["a", "b"], lambda c: [{"store_sku": c}])

    assert sum(esperas) == 0


def test_categoria_agotada_no_degrada_la_tienda(esperas):
    def scrape(categoria):
        return [] if categoria == "helados" else [{"store_sku": categoria}]

    resultado = _barrer(["pan", "helados"], scrape, is_sold_out=lambda c: True)

    assert _estado(resultado) == "SUCCESS"
    assert resultado.sold_out_categories == {"helados"}
    assert resultado.empty_categories == set()
    assert resultado.categories_ok == 2


def test_categoria_vacia_que_no_esta_agotada_sigue_siendo_partial(esperas):
    def scrape(categoria):
        return [] if categoria == "muerta" else [{"store_sku": categoria}]

    resultado = _barrer(["pan", "muerta"], scrape, is_sold_out=lambda c: False)

    assert _estado(resultado) == "PARTIAL"
    assert resultado.empty_categories == {"muerta"}
