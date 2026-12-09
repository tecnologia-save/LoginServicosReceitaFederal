"""O bloqueio por automação é transitório: esperar é a resposta do portal.

Medido em 09/12/2026, no Save Guias: das 17 runs bloqueadas do dia, TODAS
processaram zero empresas. O bloqueio pega a PRIMEIRA representação, com o
login, o diálogo do certificado e o dispositivo já pagos.

A escala das esperas vem do `perfil.py` do rpa-consulta-contencioso, que
bate no mesmo bloqueio e sobrevive a ele.
"""
import pytest

from servicos_rf_login import login


class _Pagina:
    """Página que só sabe esperar — e anota quanto esperou."""

    def __init__(self):
        self.esperas = []
        self.restauracoes = 0

    def wait_for_timeout(self, ms):
        self.esperas.append(ms)


def _sempre_bloqueia(page, cnpj, **_):
    raise login.BloqueioPorAutomacao("o portal bloqueou o acesso")


def _bloqueia_n_vezes(n):
    estado = {"vezes": 0}

    def rodada(page, cnpj, **_):
        if estado["vezes"] < n:
            estado["vezes"] += 1
            raise login.BloqueioPorAutomacao("o portal bloqueou o acesso")
        return True

    return rodada


@pytest.fixture(autouse=True)
def _sem_restaurar(monkeypatch):
    """`_restaurar_formulario` fala com o DOM; aqui só contamos."""
    chamadas = {"n": 0}

    def contar(page):
        chamadas["n"] += 1
        page.restauracoes += 1

    monkeypatch.setattr(login, "_restaurar_formulario", contar)
    return chamadas


def test_sem_a_lista_o_comportamento_e_o_de_antes(monkeypatch):
    """O padrão é vazio, e isso protege o Save Process.

    Ele usa a mesma biblioteca e não pediu mudança nenhuma. Sem a lista,
    o bloqueio sobe na hora — nenhuma espera, nenhuma segunda rodada.
    """
    monkeypatch.setattr(login, "_representar_uma_rodada", _sempre_bloqueia)
    page = _Pagina()

    with pytest.raises(login.BloqueioPorAutomacao):
        login._representar_cnpj_procurador(page, "12345678000195")

    assert page.esperas == []


def test_espera_a_escala_inteira_antes_de_desistir(monkeypatch):
    """Quatro esperas, CINCO rodadas.

    A última espera tem de ser seguida de uma tentativa: esperar 120 s
    para não tentar nada é só atrasar o fracasso.
    """
    rodadas = {"n": 0}

    def contar_e_bloquear(page, cnpj, **_):
        rodadas["n"] += 1
        raise login.BloqueioPorAutomacao("o portal bloqueou o acesso")

    monkeypatch.setattr(login, "_representar_uma_rodada", contar_e_bloquear)
    page = _Pagina()

    with pytest.raises(login.BloqueioPorAutomacao):
        login._representar_cnpj_procurador(
            page, "12345678000195",
            esperas_bloqueio_ms=login.ESPERAS_BLOQUEIO_MS_SUGERIDAS)

    assert page.esperas == [15_000, 30_000, 60_000, 120_000]
    assert rodadas["n"] == 5


def test_a_rodada_que_passa_devolve_e_para_de_esperar(monkeypatch):
    """Bloqueou duas vezes e na terceira entrou: não espera as outras duas."""
    monkeypatch.setattr(login, "_representar_uma_rodada", _bloqueia_n_vezes(2))
    page = _Pagina()

    assert login._representar_cnpj_procurador(
        page, "12345678000195",
        esperas_bloqueio_ms=login.ESPERAS_BLOQUEIO_MS_SUGERIDAS) is True
    assert page.esperas == [15_000, 30_000]


def test_restaura_o_formulario_antes_de_tentar_de_novo(monkeypatch):
    """Sem restaurar, a rodada seguinte lê a mensagem de erro ANTIGA.

    Ela concluiria bloqueio sem ter tentado nada, e as quatro esperas
    viravam teatro — o portal nunca seria consultado de novo.
    """
    monkeypatch.setattr(login, "_representar_uma_rodada", _bloqueia_n_vezes(1))
    page = _Pagina()

    login._representar_cnpj_procurador(
        page, "12345678000195", esperas_bloqueio_ms=(15_000,))

    assert page.restauracoes == 1


def test_a_recusa_de_procuracao_nao_entra_no_recuo(monkeypatch):
    """Só o BLOQUEIO é transitório.

    Procuração recusada é resposta definitiva: esperar quatro minutos para
    ouvir a mesma coisa atrasa a run e não muda o desfecho.
    """
    def recusa(page, cnpj, **_):
        raise login.RepresentacaoRejeitadaPeloPortal("sem procuracao")

    monkeypatch.setattr(login, "_representar_uma_rodada", recusa)
    page = _Pagina()

    with pytest.raises(login.RepresentacaoRejeitadaPeloPortal):
        login._representar_cnpj_procurador(
            page, "12345678000195",
            esperas_bloqueio_ms=login.ESPERAS_BLOQUEIO_MS_SUGERIDAS)

    assert page.esperas == []


def test_o_log_anuncia_cada_espera(monkeypatch):
    """O vigia do runner mata run silenciosa, e 120 s mudos seriam isso.

    A biblioteca fala por `print`, que não chega ao log da plataforma —
    por isso o `log` é injetado.
    """
    monkeypatch.setattr(login, "_representar_uma_rodada", _bloqueia_n_vezes(3))
    page = _Pagina()
    ditas = []

    login._representar_cnpj_procurador(
        page, "12345678000195",
        esperas_bloqueio_ms=login.ESPERAS_BLOQUEIO_MS_SUGERIDAS,
        log=lambda msg, **kw: ditas.append((msg, kw)))

    assert len(ditas) == 3
    assert all("espera_ms" in kw for _msg, kw in ditas)
    assert [kw["espera_ms"] for _msg, kw in ditas] == [15_000, 30_000, 60_000]
