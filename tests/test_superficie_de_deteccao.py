"""O que o navegador conta sobre si mesmo antes de qualquer captcha aparecer."""
import inspect

from servicos_rf_login import login


def _fonte_do_lancamento() -> str:
    """Só o CÓDIGO — comentários fora.

    A primeira versão procurava a palavra na fonte inteira e reprovava o
    comentário que EXPLICA a remoção. É o mesmo engano que já apareceu duas
    vezes nesta suíte: procurar termo solto reprova o texto que documenta o
    acerto. O que importa é o que o Chrome recebe, não o que está escrito ao
    lado.
    """
    linhas = inspect.getsource(login.main).splitlines()
    return chr(10).join(l for l in linhas if not l.lstrip().startswith("#"))


def test_sem_porta_de_depuracao_aberta():
    """`--remote-debugging-port=9222` saiu em 10/09/2026.

    Ninguém se conectava nela — era a única referência a 9222 nos três repos —
    e custava duas coisas: marcador de automação, e um navegador AUTENTICADO no
    e-CAC dirigível por qualquer processo local.
    """
    assert "remote-debugging-port" not in _fonte_do_lancamento()


def test_nao_repassa_o_disfarce_que_o_patchright_ja_faz():
    """O disfarce continua ativo — só não é NOSSO. Invertido em 1825527.

    A versão anterior deste teste exigia as duas linhas no nosso código,
    e a razão escrita era boa: sem elas `navigator.webdriver` responde
    `true`, e o hCaptcha escala dificuldade quando desconfia — uma sessão
    levou 17 desafios seguidos em 09-10/09/2026.

    O que estava errado era a premissa de que QUEM faz isso somos nós.
    Não somos: o patchright é um fork do Playwright feito justamente para
    isso, e injeta os dois por conta própria. Conferido no driver dele,
    `driver/package/lib/coreBundle.js`:

        browser.launchOptions.args.push(
            `--disable-blink-features=AutomationControlled`);
        ignoreDefaultArgs: ["--enable-automation"],

    Repassar à mão era redundância, e redundância num `launch_kwargs` é
    pior que inútil: ela faz parecer que mexer ali muda alguma coisa.

    E é honesto registrar o tamanho do efeito: a remoção foi medida no
    Save Guias e NÃO mudou a taxa de bloqueio — 28% antes, 29% depois.
    Ou seja, isto nunca foi a causa do bloqueio, e o banner de automação
    que o Chrome mostra nunca foi prova de nada.
    """
    fonte = _fonte_do_lancamento()
    assert "--disable-blink-features=AutomationControlled" not in fonte, (
        "o patchright ja injeta; repassar sugere que a linha e o que protege")
    assert 'ignore_default_args=["--enable-automation"]' not in fonte
