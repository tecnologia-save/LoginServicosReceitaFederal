"""Login nos Serviços da Receita Federal via Patchright com client_certificates.

Uso básico (lê certificado do .env):
    from servicos_rf_login import fazer_login
    p, context, page = fazer_login()

Uso por nome (busca em C:\\Certificados e lê a senha do senhas.json):
    from servicos_rf_login import fazer_login
    p, context, page = fazer_login(cert_name="Save Tecnologia")
    p, context, page = fazer_login(cert_name="DSR")       # match parcial
    p, context, page = fazer_login(cert_name="save tec")  # match fuzzy

Uso com caminho completo (planilha, formulário, etc.):
    from servicos_rf_login import fazer_login
    p, context, page = fazer_login(
        cert_pfx_path="C:\\\\Certificados\\\\empresa.pfx",
        cert_pfx_passphrase="senha123",
    )

Prioridade de resolução do certificado:
    1. cert_pfx_path + cert_pfx_passphrase (explícito)
    2. cert_name (busca em C:\\Certificados + senhas.json)
    3. CERT_NAME do .env (busca em C:\\Certificados + senhas.json)
    4. CERT_PFX_PATH + CERT_PFX_PASSPHRASE do .env (caminho direto)
"""
import difflib
import json
import os
import random as _random
import re
import re as _re
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

load_dotenv()

from patchright.sync_api import sync_playwright
from resolvedor_captcha import (
    TIPO_BOLA,
    TIPO_CARTAO_ANIMAL,
    TIPO_DESCONHECIDO,
    TIPO_GRADE,
    TIPO_GRADE_FUSED,
    TIPO_IMAGEM,
    TIPO_NENHUM,
    abrir_desafio,
    captcha_presente,
    detectar_tipo_captcha,
    solve_hcaptcha,
)

from .log_manager import registrar_erro


def host_da_url(url) -> str:
    """Somente o hostname. Nunca path, query ou fragment.

    A URL do fluxo OAuth do gov.br carrega `state`, `nonce` e `code_challenge`
    na query — e, em algumas etapas, o identificador do contribuinte. Nada
    disso tem valor operacional: o que se acompanha, esperando o
    redirecionamento, e em QUAL host o navegador esta.

    Devolve "?" quando nao ha host legivel, para que o log nunca vire uma
    excecao nem caia no fallback de imprimir a URL inteira.
    """
    try:
        return urlsplit(str(url or "")).hostname or "?"
    except ValueError:
        return "?"

def garantir_janela_maximizada(page) -> str:
    """Deixa a janela do Chrome maximizada. Devolve o estado ANTERIOR.

    "maximized"/"fullscreen" = já estava, nada feito; "normal"/"minimized" =
    estava fora e foi maximizada; "" = não deu para ler nem ajustar. Nunca
    levanta.

    Visto pelo Jean por RDP na VM do Jurídico, RUN-ac11ba1a (14/09/2026): logo
    depois do login a janela saiu de maximizada, e a mesma run terminou com

        Não foi possível encerrar a sessão pelo portal — ... Itens visíveis no
        menu: (nenhum lido)

    com o menu do avatar procurado numa janela estreita, onde o portal troca o
    cabeçalho pelo responsivo. A ligação entre as duas coisas é SUSPEITA, não
    prova. A causa do "desmaximizar" também não está fechada: o duplo-clique
    físico que confirma a janela de certificado é o primeiro candidato, mas em
    dev ele é o caminho de TODAS as confirmações (47 de 47 em 10 dias) e o
    logout funcionou em 11 das 13 runs com ele. Na VM a diferença provável é a
    sessão RDP.

    Por isso a correção não depende da causa: pergunta ao próprio Chrome (CDP)
    em que estado a janela está e maximiza de volta — sem mouse, sem foco. O
    log só aparece quando havia algo a corrigir, e diz o estado encontrado.
    """
    sessao = None
    try:
        sessao = page.context.new_cdp_session(page)
        janela = sessao.send("Browser.getWindowForTarget")
        antes = (janela.get("bounds") or {}).get("windowState") or ""
        if antes in ("maximized", "fullscreen"):
            return antes
        # De "minimized" o Chrome não vai direto para "maximized".
        if antes == "minimized":
            sessao.send("Browser.setWindowBounds", {
                "windowId": janela["windowId"], "bounds": {"windowState": "normal"}})
        sessao.send("Browser.setWindowBounds", {
            "windowId": janela["windowId"], "bounds": {"windowState": "maximized"}})
        print(f"[janela] Chrome estava '{antes or '?'}' — maximizado de novo.")
        return antes
    except Exception as e:  # noqa: BLE001 — conferir a janela não pode derrubar nada
        print(f"[janela] Não deu para conferir a janela do Chrome ({type(e).__name__}).")
        return ""
    finally:
        try:
            if sessao is not None:
                sessao.detach()
        except Exception:  # noqa: BLE001, S110
            pass


try:
    from .cert_dialog import selecionar_certificado_no_dialogo as _selecionar_cert_dialog
    from .cert_dialog import _achar_dialogo as _achar_dialogo_cert
    _CERT_DIALOG_OK = True
except Exception:
    _CERT_DIALOG_OK = False

# URL de login dos Serviços da Receita Federal (gov.br SSO)
SERVICOS_RF_URL = "https://servicos.receitafederal.gov.br/"

# Domínio de sucesso — quando a URL contiver isso, o login foi concluído
SERVICOS_RF_DOMAIN = "servicos.receita.fazenda.gov.br"

# Pasta padrão onde os certificados e senhas.json ficam armazenados
CERT_DIR = Path(r"C:\Certificados")

# Origens para as quais o certificado será apresentado
CERT_ORIGINS = [
    "https://certificado.sso.acesso.gov.br",
    "https://sso.acesso.gov.br",
    "https://acesso.gov.br",
    "https://cav.receita.fazenda.gov.br",
    "https://solucoes.receita.fazenda.gov.br",
    "https://sinac.cav.receita.fazenda.gov.br",
    "https://servicos.receita.fazenda.gov.br",
    "https://restituicao.receita.fazenda.gov.br",
    "https://www.restituicao.receita.fazenda.gov.br",
    "https://cte.fazenda.gov.br",
    "https://www.cte.fazenda.gov.br",
    "https://nfe.fazenda.gov.br",
    "https://www.nfe.fazenda.gov.br",
    "https://receita.fazenda.gov.br",
    "https://www.receita.fazenda.gov.br",
]

# Seletores tentados em ordem para o botão "Seu certificado digital"
# Seletores tentados em ordem para "Entrar com gov.br".
#
# Era UM XPath posicional — `//*[@id="home-heading"]/div[1]/div/button` — em dois
# lugares do arquivo. Em 08/09/2026 ele parou de casar: a RUN-002583a5 morreu com
# "botão 'Entrar com gov.br' não encontrado. TimeoutError" enquanto o botão
# estava VISÍVEL no canto superior direito da tela. XPath por posição quebra com
# qualquer `div` que a Receita insira no caminho, e não avisa — só some.
#
# Mesma estrutura de CERT_SELECTORS abaixo, e pelo mesmo motivo: o primeiro é o
# específico (barato quando o DOM está como se espera), e os seguintes são por
# TEXTO, que sobrevive a rearranjo de layout.
GOVBR_SELECTORS = [
    'xpath=//*[@id="home-heading"]/div[1]/div/button',
    "#home-heading button",
    "button:has-text('Entrar com gov.br')",
    "a:has-text('Entrar com gov.br')",
    "[aria-label*='Entrar com gov.br']",
    "button:has-text('Entrar com')",
    "text=Entrar com gov.br",
]

CERT_SELECTORS = [
    "#login-certificate",
    "a:has-text('Seu certificado digital')",
    "button:has-text('Seu certificado digital')",
    "text=Seu certificado digital",
    "[data-sso-type='certificate']",
]


# Onde a política do Chrome vive no Windows. As três chaves, porque a instalação
# varia: 32/64 bits e por-máquina/por-usuário.
_CHAVES_POLITICA_CERT = (
    (r"SOFTWARE\Policies\Google\Chrome\AutoSelectCertificateForUrls", "HKLM"),
    (r"SOFTWARE\WOW6432Node\Policies\Google\Chrome\AutoSelectCertificateForUrls", "HKLM"),
    (r"SOFTWARE\Policies\Google\Chrome\AutoSelectCertificateForUrls", "HKCU"),
)


def politica_de_certificado_instalada() -> bool:
    """A política que faz o Chrome escolher o certificado sozinho existe AQUI?

    Isto era ASSUMIDO, e a suposição estava errada nesta máquina.

    `--auto-select-certificate-for-urls` na linha de comando NÃO é um switch do
    Chrome: o mecanismo real é a política corporativa `AutoSelectCertificateForUrls`,
    lida do registro. A flag é aceita em silêncio e ignorada — não há erro, não
    há log, o Chrome simplesmente pergunta.

    Com `policy_ok=True` fixo, o fallback que clica no diálogo nunca era armado,
    e a automação ficava parada num diálogo que ninguém ia fechar. Observado com
    DOIS certificados instalados e de novo com UM só, o que descarta a teoria de
    "candidato ambíguo": nunca esteve valendo.

    Perguntar ao registro faz as duas máquinas funcionarem: onde a política
    existe, o Chrome resolve e ninguém clica; onde não existe, o fallback entra.
    Falha de leitura devolve False — o custo de armar o clicador à toa é uma
    thread ociosa; o de NÃO armar é a run travar.
    """
    try:
        import winreg
    except Exception:  # noqa: BLE001 — fora do Windows não há política nenhuma
        return False
    raizes = {"HKLM": winreg.HKEY_LOCAL_MACHINE, "HKCU": winreg.HKEY_CURRENT_USER}
    for caminho, raiz in _CHAVES_POLITICA_CERT:
        try:
            with winreg.OpenKey(raizes[raiz], caminho) as chave:
                if winreg.QueryInfoKey(chave)[1] > 0:   # ao menos um valor
                    return True
        except OSError:
            continue
        except Exception:  # noqa: BLE001
            continue
    return False


def _build_auto_select_cert_flag(subject_cn: str = "") -> str:
    """Constrói --auto-select-certificate-for-urls filtrando pelo CN do cert selecionado.

    Em vez de passar o .pfx ao Patchright (cujo proxy TLS do Node falha com
    ICP-Brasil — SSL alert 40), o Chrome apresenta o certificado JÁ INSTALADO no
    Windows Certificate Store nativamente (CAPI). Com o CN definido, o Chrome
    escolhe exatamente o cert correto quando há múltiplos instalados, sem diálogo.
    Sem CN, usa filtro vazio (primeiro disponível).
    """
    subject_cn = (subject_cn or os.getenv("CERT_SUBJECT_CN", "")).strip()
    filt = {"SUBJECT": {"CN": subject_cn}} if subject_cn else {}
    patterns = [
        "https://[*.]acesso.gov.br",
        "https://[*.]receita.fazenda.gov.br",
        "https://[*.]fazenda.gov.br",
        "https://[*.]receitafederal.gov.br",
    ]
    entries = json.dumps(
        [{"pattern": p, "filter": filt} for p in patterns],
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return f"--auto-select-certificate-for-urls={entries}"


# ---------------------------------------------------------------------------
# Resolução do certificado
# ---------------------------------------------------------------------------

def _carregar_senhas() -> dict[str, str]:
    """Carrega o mapeamento filename → senha do senhas.json em C:\\Certificados."""
    senhas_file = CERT_DIR / "senhas.json"
    if not senhas_file.exists():
        print("[cert] senhas.json não encontrado no diretório de certificados.")
        return {}
    try:
        return json.loads(senhas_file.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"[cert] Erro ao ler senhas.json: {type(e).__name__}")
        return {}


def _listar_certs_disponiveis() -> list[str]:
    """Retorna os nomes dos arquivos .pfx/.p12 em C:\\Certificados."""
    if not CERT_DIR.exists():
        return []
    return [
        f.name
        for f in CERT_DIR.iterdir()
        if f.suffix.lower() in {".pfx", ".p12"}
    ]


def _buscar_cert_por_nome(nome: str) -> tuple[str, str] | tuple[None, None]:
    """Encontra o melhor certificado em C:\\Certificados que dê match com `nome`.

    Estratégia (em ordem de prioridade):
        1. Correspondência exata do stem (ex: "DSR" → "DSR.pfx")
        2. O stem do arquivo contém `nome` (ex: "save tec" contém "save")
           OU `nome` contém o stem do arquivo
        3. Match fuzzy via difflib (similaridade ≥ 0.4)

    Em todos os casos a comparação é case-insensitive e ignora espaços extras.
    A senha é lida automaticamente do senhas.json.

    Returns:
        (caminho_absoluto, senha) ou (None, None) se nenhum cert for encontrado.
    """
    certs = _listar_certs_disponiveis()
    if not certs:
        print("[cert] Nenhum certificado (.pfx/.p12) encontrado no diretório de certificados.")
        return None, None

    senhas = _carregar_senhas()
    nome_lower = nome.strip().lower()

    # ---- 1) Correspondência exata pelo stem ----
    for filename in certs:
        stem = Path(filename).stem.strip().lower()
        if stem == nome_lower:
            return _retornar_cert(filename, senhas)

    # ---- 2) Substring bidirecional ----
    # O nome informado está contido no stem do arquivo  →  "save" bate em "Save Tecnologia"
    # O stem do arquivo está contido no nome informado  →  "DSR" bate em "DSR backup"
    substring_matches = [
        fn for fn in certs
        if nome_lower in Path(fn).stem.strip().lower()
        or Path(fn).stem.strip().lower() in nome_lower
    ]
    if len(substring_matches) == 1:
        return _retornar_cert(substring_matches[0], senhas)
    if len(substring_matches) > 1:
        # Múltiplos matches de substring: escolhe o cujo stem é mais próximo (menor diferença de tamanho)
        substring_matches.sort(key=lambda fn: abs(len(Path(fn).stem) - len(nome)))
        print(f"[cert] Múltiplos matches ({len(substring_matches)}) para o nome "
              "informado; usando o mais próximo.")
        return _retornar_cert(substring_matches[0], senhas)

    # ---- 3) Match fuzzy (difflib) ----
    stems = [Path(fn).stem.strip().lower() for fn in certs]
    close = difflib.get_close_matches(nome_lower, stems, n=1, cutoff=0.4)
    if close:
        idx = stems.index(close[0])
        print("[cert] Certificado resolvido por correspondência aproximada.")
        return _retornar_cert(certs[idx], senhas)

    print(f"[cert] Nenhum certificado encontrado para o nome informado "
          f"({len(certs)} disponível(is)).")
    return None, None


def _retornar_cert(filename: str, senhas: dict) -> tuple[str, str] | tuple[None, None]:
    """Monta o caminho absoluto e busca a senha no senhas.json."""
    caminho = str(CERT_DIR / filename)
    senha = senhas.get(filename)
    if not senha:
        print("[cert] Senha não encontrada em senhas.json para o certificado indicado.")
        return None, None
    print("[cert] Certificado selecionado.")
    return caminho, senha


def _resolver_certificado(
    cert_pfx_path: str | None,
    cert_pfx_passphrase: str | None,
    cert_name: str | None,
    project_dir: Path,
) -> tuple[str, str] | tuple[None, None]:
    """Resolve o caminho e a senha do certificado.

    Prioridade:
        1. cert_pfx_path + cert_pfx_passphrase  (parâmetros explícitos)
        2. cert_name                             (busca em C:\\Certificados)
        3. CERT_NAME do .env                     (busca em C:\\Certificados)
        4. CERT_PFX_PATH + CERT_PFX_PASSPHRASE  (caminho direto no .env)
    """
    # 1) Parâmetros explícitos de caminho
    if cert_pfx_path and cert_pfx_passphrase:
        if not os.path.isfile(cert_pfx_path):
            print("[cert] Arquivo de certificado não encontrado.")
            return None, None
        print("[cert] Usando certificado PFX informado por parâmetro.")
        return cert_pfx_path, cert_pfx_passphrase

    # 2) Nome fornecido como parâmetro → busca em C:\Certificados
    if cert_name:
        path, pw = _buscar_cert_por_nome(cert_name)
        if path and pw:
            return path, pw

    # 3 e 4) Lê do .env
    load_dotenv(dotenv_path=project_dir / ".env", override=True)

    # 3) CERT_NAME no .env → busca em C:\Certificados
    name_env = os.environ.get("CERT_NAME")
    if name_env:
        path, pw = _buscar_cert_por_nome(name_env)
        if path and pw:
            return path, pw

    # 4) Caminho direto no .env
    path_env = os.environ.get("CERT_PFX_PATH")
    pass_env = os.environ.get("CERT_PFX_PASSPHRASE")
    if path_env and pass_env:
        if not os.path.isfile(path_env):
            print("[cert] Arquivo de certificado não encontrado.")
            return None, None
        print("[cert] Usando certificado PFX indicado pelo ambiente.")
        return path_env, pass_env

    print(
        "[cert] Nenhuma configuração de certificado encontrada. "
        "Forneça cert_name, cert_pfx_path+passphrase, ou configure o .env."
    )
    return None, None


# ---------------------------------------------------------------------------
# Helpers do navegador
# ---------------------------------------------------------------------------

def _configurar_download(user_data_dir: str) -> None:
    """Configura o diretório de download do perfil Chrome para a pasta Downloads do usuário."""
    downloads_dir = str(Path.home() / "Downloads")
    prefs_dir = Path(user_data_dir) / "Default"
    prefs_dir.mkdir(parents=True, exist_ok=True)
    prefs_file = prefs_dir / "Preferences"

    try:
        prefs = json.loads(prefs_file.read_text(encoding="utf-8")) if prefs_file.exists() else {}
    except Exception:
        prefs = {}

    prefs.setdefault("download", {})
    prefs["download"]["default_directory"] = downloads_dir
    prefs["download"]["prompt_for_download"] = False
    prefs["download"]["directory_upgrade"] = True
    prefs.setdefault("savefile", {})
    prefs["savefile"]["default_directory"] = downloads_dir
    prefs.setdefault("plugins", {})
    prefs["plugins"]["always_open_pdf_externally"] = True

    prefs_file.write_text(json.dumps(prefs), encoding="utf-8")


def _build_client_certificates(cert_path: str, cert_pass: str) -> list[dict]:
    """Monta a lista de client_certificates para todas as origens relevantes."""
    return [
        {"origin": origin, "pfxPath": cert_path, "passphrase": cert_pass}
        for origin in CERT_ORIGINS
    ]


def _refazer_entrada_govbr(page) -> bool:
    """Volta ao portal e refaz o caminho ATÉ a tela de escolha do certificado.

    Recarregar a home não basta: o botão "Seu certificado digital" só existe
    depois de "Entrar com gov.br". Uma tentativa que só recarrega procura, na
    home, um botão que vive duas telas adiante — e falha sempre.
    """
    try:
        page.goto(SERVICOS_RF_URL, wait_until="domcontentloaded", timeout=30_000)
    except Exception:  # noqa: BLE001
        print("  -> Falha ao reabrir o portal.")
        return False
    # Teto curto: o aceite de cookies já está no perfil e o tutorial não volta.
    # RUN-74516863 (15/09/2026) pagou os 20 s inteiros aqui, com "[popup] Não
    # apareceram em 20s: cookies, tutorial".
    _fechar_popups_iniciais(page, teto_s=ESPERA_PELO_OUTRO_POPUP_S)
    if _ja_logado(page):
        return True
    if not _clicar_entrar_govbr(page):
        return False
    try:
        page.wait_for_load_state("domcontentloaded", timeout=20_000)
    except Exception:  # noqa: BLE001, S110 — a espera de load é best-effort
        pass
    return _aguardar_saida_da_home(page, "captcha-pos-govbr-refeito") != "captcha_falhou"


# Depois de "Entrar com gov.br", quanto esperar a tela SAIR da home.
#
# RUN-74516863 (15/09/2026), print do Jean: o log dizia "Procurando botão 'Seu
# certificado digital'" e a tela ainda era a home do portal, com um hCaptcha de
# grade aberto por cima ("Selecione tudo o que cabe num bolso"):
#
#     13:49:16  -> clicado.
#     13:49:16  -> navegação após 'Entrar com gov.br' concluída.
#     13:49:21  [captcha] Nenhum captcha na página.
#     13:49:22  Procurando botão 'Seu certificado digital'...
#     13:49:55  -> botão 'Seu certificado digital' não encontrado.
#     13:49:55  -> Refazendo a entrada pelo gov.br...
#
# O clique não navega na hora: às vezes o portal abre o captcha na própria
# home, e só depois de resolvido vai ao sso.acesso.gov.br. "Navegação
# concluída" era o `domcontentloaded` da MESMA página, a verificação de captcha
# desistiu antes de ele aparecer, e o recomeço jogou fora o desafio aberto.
#
# Agora a espera é pelo que importa: a URL sair do portal, ou a sessão logada.
# Captcha que aparecer nesse meio é resolvido, e o prazo recomeça depois dele.
TETO_SAIDA_DA_HOME_S = 30.0


def _aguardar_saida_da_home(page, etapa: str,
                            teto_s: float = TETO_SAIDA_DA_HOME_S) -> str:
    """Espera a tela sair da home do portal depois de "Entrar com gov.br".

    Devolve "saiu" (outra URL, normalmente o sso.acesso.gov.br), "logado",
    "captcha_falhou" ou "parado" (o teto venceu sem mudança nenhuma).
    """
    host_do_portal = urlsplit(SERVICOS_RF_URL).hostname or ""
    fim = time.monotonic() + teto_s
    while True:
        if _ja_logado(page):
            return "logado"
        try:
            host = urlsplit(page.url).hostname or ""
        except Exception:  # noqa: BLE001 — página no meio da troca
            host = ""
        if host and host != host_do_portal:
            return "saiu"
        if captcha_presente(page):
            print(f"[{etapa}] captcha abriu na home do portal, antes do gov.br — resolvendo.")
            if not _try_solve_captcha(page, etapa):
                return "captcha_falhou"
            fim = time.monotonic() + teto_s
            continue
        if time.monotonic() >= fim:
            print(f"[{etapa}] a tela não saiu da home em {teto_s:.0f}s.")
            return "parado"
        try:
            page.wait_for_timeout(500)
        except Exception:  # noqa: BLE001
            return "parado"


# Quanto esperar a tela do gov.br ficar PRONTA antes de clicar em "Seu
# certificado digital".
#
# Visto pelo Jean na VM do Jurídico, RUN-0f2765c6 (14/09/2026): "a tela nem
# terminou de carregar, e o botão de certificado já é clicado". O log mostra
# o mesmo, duas vezes na mesma run:
#
#     13:31:21  [captcha] Captcha resolvido na iteração 1!
#     13:31:21  -> match com: #login-certificate          (mesmo segundo)
#     13:31:38  Botão parado há 16s (frames hCaptcha no DOM: 2) — recarregando
#     13:31:39  Após recarregar: botão de volta — clicando de novo  (1s depois)
#     13:32:40  -> Timeout aguardando o portal autenticado.
#
# "Visível" não é "pronto": o botão aparece antes de o gov.br terminar de
# carregar — inclusive os dois frames do hCaptcha que a página mantém. Clicado
# nesse intervalo, ele gira e nunca navega; nem recarregar resolve se o novo
# clique também sai cedo. O refresh do Jean funcionou porque ninguém clicou
# logo depois.
#
# O teto existe para nunca travar aqui: esgotado, clica assim mesmo — que é o
# comportamento de antes — e o log diz o que faltou.
TETO_TELA_PRONTA_S = 20.0
PASSO_TELA_PRONTA_S = 0.25
ESTAVEL_POR_PASSOS = 6          # 1,5s com o mesmo número de frames do hCaptcha


def _ready_state(page) -> str:
    """`document.readyState`. Sem como perguntar, responde "complete": não
    saber não pode virar espera de 20s em cada clique."""
    try:
        return str(page.evaluate("document.readyState"))
    except Exception:  # noqa: BLE001
        return "complete"


def _aguardar_tela_pronta(page, teto_s: float = TETO_TELA_PRONTA_S) -> bool:
    """Espera a tela terminar de carregar antes de um clique que dispara o SSO.

    Pronta = `load` disparado, `document.readyState == "complete"`, cada frame
    do hCaptcha com `load` próprio, e o NÚMERO desses frames parado por 1,5s
    (o widget costuma injetar o segundo frame depois do primeiro).

    Devolve True se ficou pronta dentro do teto. Nunca levanta.
    """
    inicio = time.monotonic()
    try:
        page.wait_for_load_state("load", timeout=int(teto_s * 1000))
    except Exception:  # noqa: BLE001, S110 — best-effort; o laço abaixo confere
        pass

    anterior, estavel, frames_prontos = -2, 0, set()
    estado, n = "?", -1
    for _ in range(max(1, int(teto_s / PASSO_TELA_PRONTA_S))):
        estado = _ready_state(page)
        n = _frames_hcaptcha(page)
        try:
            for f in page.frames:
                url = f.url or ""
                if "hcaptcha.com" in url and url not in frames_prontos:
                    f.wait_for_load_state("load", timeout=2_000)
                    frames_prontos.add(url)
        except Exception:  # noqa: BLE001, S110 — frame que some no meio
            pass
        estavel = estavel + 1 if n == anterior else 0
        anterior = n
        if estado == "complete" and estavel >= ESTAVEL_POR_PASSOS:
            print(f"  -> Tela pronta em {time.monotonic() - inicio:.1f}s "
                  f"(readyState=complete, frames hCaptcha={n}).")
            return True
        time.sleep(PASSO_TELA_PRONTA_S)

    print(f"  -> Tela NÃO ficou pronta em {teto_s:.0f}s (readyState={estado}, "
          f"frames hCaptcha={n}) — clicando assim mesmo.")
    return False


def _clicar_certificado(page) -> bool:
    """Tenta clicar no botão 'Seu certificado digital' usando múltiplos seletores."""
    for i, sel in enumerate(CERT_SELECTORS):
        try:
            loc = page.locator(sel).first
            loc.wait_for(state="visible", timeout=20_000 if i == 0 else 2_000)
            # Visível não é pronto — ver `TETO_TELA_PRONTA_S`.
            _aguardar_tela_pronta(page)
            loc.click()
            return True
        except Exception:
            continue
    print("  -> botão 'Seu certificado digital' não encontrado.")
    return False


# Quanto o botão "Seu certificado digital" pode ficar girando antes de a página
# ser recarregada.
#
# Visto AO VIVO pelo Jean em 14/09/2026, por RDP na VM do Jurídico, durante a
# RUN-b48d4f5c: clicado, o botão ficou girando — sem janela de certificado, sem
# navegar. Ele deu refresh e o login concluiu no segundo seguinte:
#
#     13:16:05  -> certificado apresentado; navegação seguiu.
#     13:16:13  Aguardando redirecionamento final ... (até 60s)
#     13:17:01  -> Redirecionamento confirmado.        (depois do refresh)
#
# Na RUN-7f35d298, minutos antes e sem ninguém na tela, a mesma espera bateu os
# 60s três vezes e a run morreu no login. Esperar mais não destrava; recarregar
# destrava. O que a automação fazia depois do timeout — refazer a entrada pelo
# gov.br do zero — também não.
#
# Por que 45s — e por que os 15s da primeira versão estavam ERRADOS.
#
# O giro não é o gov.br travado: o clique em "Seu certificado digital" dispara
# um hCaptcha, e o desafio só aparece de 15 a 19s depois. Enquanto ninguém o
# resolve, o botão gira. O Jean viu na RUN-0f2765c6, já com os 15s valendo:
#
#     13:32:40  [cert] Tentativa 2/3 — clique
#     ~13:32:57 na tela: "Selecione todos os objetos feitos de madeira",
#               com o botão ainda girando atrás
#
# Na tentativa 1 da mesma run o recarregar saiu aos 16s — no instante em que o
# desafio ia aparecer — e o jogou fora. Recarregar cedo não destrava: destrói a
# única coisa que destravaria. Quem resolve agora é o vigia de captcha TARDIO
# no laço de redirecionamento (`MAX_CAPTCHAS_TARDIOS`); recarregar fica como
# último recurso para quando nem captcha, nem janela, nem navegação vieram.
#
# Também na estação do Jean o giro às vezes termina sozinho, com a janela de
# certificado chegando tarde: RUN-69ace0ce, 08/09, clique às 18:39:13, janela
# às 18:40:10, login concluído.
SEGUNDOS_BOTAO_CERTIFICADO_PARADO = 45.0
HOST_SSO_GOVBR = "sso.acesso.gov.br"
# Quantas vezes, por tentativa, o laço de redirecionamento resolve um hCaptcha
# que chegou depois do clique. Dois: o hCaptcha costuma emendar um segundo
# desafio quando erra ou desconfia do primeiro.
MAX_CAPTCHAS_TARDIOS = 2

# Quanto o laço pós-certificado espera o portal AUTENTICAR antes de RECARREGAR
# a página parada.
#
# Era 60 s. RUN de 21/09/2026 (10:45–10:46): o certificado foi aceito
# ("navegação seguiu"), o host já era o do portal, mas a tela devolveu um 404
# que nenhum seletor de erro conhecido pegou — e a espera cega gastou os 60 s
# inteiros contra uma página que só um `reload` destravava. O operador
# recarregou à mão e o portal já estava autenticado, pronto para representar; a
# automação, antes, ia caçar "Seu certificado digital" numa tela que já estava
# logada (uma etapa ATRÁS) e não saía dali.
#
# Agora espera 10 s; passado o prazo, RECARREGA e reavalia o estado REAL da
# página (autenticada? de volta ao certificado?) em vez de esperar mais — ou de
# refazer a entrada do zero — contra uma tela que já respondeu. O hCaptcha
# tardio (15–19 s após o clique) que o laço resolvia por dentro passa a ser
# tratado no reload + nova tentativa: o clique no certificado o reapresenta.
SEGUNDOS_ESPERA_REDIRECIONAMENTO = 10
# Depois do reload, quanto esperar o portal autenticado — ou a volta do botão
# de certificado — aparecer antes de decidir o próximo passo. Reusa
# `_aguardar_logado_ou_botao`.
SEGUNDOS_REAVALIACAO_POS_RELOAD = 10.0


def _dialogo_de_certificado_aberto() -> bool:
    """A janela "Selecione um certificado" está na tela agora?

    Na dúvida responde SIM. Recarregar com a janela aberta cancela a requisição
    que ela está esperando confirmar; não recarregar só custa a espera que já
    existia. Sem escopo de processo de propósito: um falso positivo aqui (outra
    janela com as mesmas palavras) só adia o recarregar, que é o lado seguro.
    """
    if not _CERT_DIALOG_OK:
        return False
    try:
        return _achar_dialogo_cert(0.5) is not None
    except Exception:  # noqa: BLE001 — incerteza vira "aberto"
        return True


def _frames_hcaptcha(page) -> int:
    """Quantos frames do hCaptcha existem no DOM. `-1` = não deu para contar.

    Só para o LOG do recarregar. Fica a hipótese, levantada na mesma sessão, de
    que um hCaptcha pendente é o que segura o botão; se for, este número dirá
    na próxima ocorrência, sem que o recarregar esconda a causa.
    """
    try:
        return sum(1 for f in page.frames if "hcaptcha.com" in (f.url or ""))
    except Exception:  # noqa: BLE001
        return -1


def _aguardar_logado_ou_botao(page, timeout_s: float = 10.0) -> str:
    """Depois do recarregar: "logado", "botao" ou "" (nenhum dos dois a tempo)."""
    fim = time.monotonic() + timeout_s
    while True:
        if _ja_logado(page):
            return "logado"
        try:
            if page.locator(CERT_SELECTORS[0]).first.is_visible():
                return "botao"
        except Exception:  # noqa: BLE001, S110 — página no meio da carga
            pass
        if time.monotonic() >= fim:
            return ""
        time.sleep(0.5)


def _destravar_botao_certificado(page, desde_clique_s: float, *,
                                 dialogo_aberto=_dialogo_de_certificado_aberto) -> str:
    """Recarrega a página quando o botão de certificado ficou parado.

    Devolve o que aconteceu, e quem chama só pede UMA decisão por tentativa:

      ""          — ainda não é hora (antes do prazo, ou fora do SSO)
      "captcha"   — há hCaptcha aguardando; recarregar o jogaria fora
      "dialogo"   — a janela de certificado está aberta; ver o docstring dela
      "frames_hcaptcha" — há frame do hCaptcha no DOM (ou não deu para contar)
      "logado"    — recarregou e o portal já entrou
      "clicado"   — recarregou, o botão voltou e foi clicado de novo
      "sem_botao" — recarregou e nem entrou nem mostrou o botão (segue a espera)
      "falhou"    — o próprio recarregar deu erro

    Ver `SEGUNDOS_BOTAO_CERTIFICADO_PARADO` para a evidência.
    """
    if desde_clique_s < SEGUNDOS_BOTAO_CERTIFICADO_PARADO:
        return ""
    if host_da_url(page.url) != HOST_SSO_GOVBR:
        return ""
    if captcha_presente(page):
        print("  -> Botão de certificado parado, mas há hCaptcha na tela — "
              "não recarrego.")
        return "captcha"
    if dialogo_aberto():
        print("  -> Botão de certificado parado, mas a janela de certificado "
              "está aberta — não recarrego.")
        return "dialogo"

    # Frame do hCaptcha na página basta para NÃO recarregar, mesmo sem desafio
    # visível ainda.
    #
    # Na RUN-0f2765c6 o recarregar saiu aos 16s com `captcha_presente` dizendo
    # "não" e 2 frames do hCaptcha no DOM — e o desafio apareceu logo depois,
    # tarde demais. A presença de frames estava certa; o detector de desafio
    # visível, não. Medido no histórico de dev (124 cliques desde 02/09): o
    # desafio chega em mediana 23s depois do clique, p90 38s, e 7% passaram de
    # 45s — o prazo sozinho não protege a cauda.
    #
    # Se o SSO mantiver esses frames SEMPRE, isto desliga o recarregar na
    # prática: volta ao comportamento anterior (timeout e nova tentativa), que
    # perde tempo mas não destrói desafio. O log abaixo registra a contagem
    # para decidir isso com dado.
    frames = _frames_hcaptcha(page)
    if frames != 0:
        print(f"  -> Botão de certificado parado há {desde_clique_s:.0f}s, mas há "
              f"{frames} frame(s) do hCaptcha na página — não recarrego (o "
              "desafio pode chegar ainda).")
        return "frames_hcaptcha"

    print(f"  -> Botão de certificado parado há {desde_clique_s:.0f}s em "
          f"{HOST_SSO_GOVBR} (frames hCaptcha no DOM: 0) — recarregando a página.")
    try:
        page.reload(wait_until="domcontentloaded", timeout=20_000)
    except Exception as e:  # noqa: BLE001
        print(f"  -> Recarregar falhou ({type(e).__name__}).")
        return "falhou"

    estado = _aguardar_logado_ou_botao(page)
    if estado == "logado":
        print("  -> Após recarregar: login já concluído.")
        return "logado"
    if estado == "botao":
        print("  -> Após recarregar: botão de volta na tela — clicando de novo.")
        return "clicado" if _clicar_certificado(page) else "sem_botao"
    print("  -> Após recarregar: nem login nem botão — sigo aguardando.")
    return "sem_botao"


_MARCAS_LIMITE_DISPOSITIVOS = (
    "numero maximo de dispositivos",
    "número máximo de dispositivos",
    "dispositivos conectados simultaneamente",
)


def _limite_de_dispositivos(page) -> bool:
    """A tarja de limite de dispositivos esta na tela?

    Casa por TRECHO e sem acento obrigatorio: a frase ja apareceu com e sem
    acentuacao dependendo de onde e renderizada, e comparar a frase inteira
    quebraria na primeira virgula que o gov.br mudasse.
    """
    try:
        texto = (page.inner_text("body", timeout=3_000) or "").lower()
    except Exception:  # noqa: BLE001 — pagina instavel nao afirma nada
        return False
    return any(m in texto for m in _MARCAS_LIMITE_DISPOSITIVOS)


def _clicar_entrar_govbr(page) -> bool:
    """Clica em "Entrar com gov.br" tentando os seletores em ordem.

    Espelha `_clicar_certificado`: o primeiro seletor ganha a espera longa
    (é o caminho esperado), os demais são verificações rápidas de fallback.
    """
    print("Clicando em 'Entrar com gov.br'...")
    achou = False
    for i, sel in enumerate(GOVBR_SELECTORS):
        try:
            loc = page.locator(sel).first
            loc.wait_for(state="visible", timeout=15_000 if i == 0 else 2_000)
        except Exception:
            continue

        # A partir daqui o botão EXISTE e está visível. O que falhar agora é
        # outra coisa, e o log precisa dizer qual.
        achou = True
        if i:
            print(f"  -> match com seletor alternativo: {sel}")
        try:
            loc.click()
            print("  -> clicado.")
            return True
        except Exception as e:
            # Clique interceptado: popup que renderizou DEPOIS da varredura.
            #
            # `_fechar_popups_iniciais` roda antes daqui, mas espera 5s pelos
            # cookies e 4s pelo tutorial — e quando o perfil do Chrome é novo
            # os dois aparecem, às vezes só depois dessas esperas vencerem. O
            # modal "Primeira vez no Portal de Serviços?" cobre o botão.
            #
            # Medido em 10/09/2026, RUN-11ca8a52, perfil `sessao-732c4178d9b8`
            # recém-criado, com as duas empresas do lote caindo aqui:
            #
            #     -> match com seletor alternativo: #home-heading button
            #     -> match com seletor alternativo: button:has-text('Entrar com')
            #     -> botão 'Entrar com gov.br' não encontrado em nenhum seletor.
            #
            # Ele ACHOU em dois seletores e mesmo assim disse "não
            # encontrado". Foi essa mensagem que me mandou procurar seletor
            # quando o problema era um véu por cima.
            print(f"  -> clique não passou ({type(e).__name__}); fechando "
                  "popups e tentando de novo.")
            _fechar_popups_iniciais(page)
            try:
                loc.click(timeout=5_000)
                print("  -> clicado depois de fechar os popups.")
                return True
            except Exception:
                continue

    if achou:
        # NÃO dizer "não encontrado" quando foi encontrado. São investigações
        # opostas: seletor errado se conserta no seletor; clique bloqueado se
        # conserta no que está por cima.
        print("  -> botão 'Entrar com gov.br' encontrado, mas o clique não "
              "passou — provavelmente há um popup ou véu sobre ele.")
    else:
        print("  -> botão 'Entrar com gov.br' não encontrado em nenhum seletor.")
    return False


# Orçamento de tempo do captcha DE LOGIN.
#
# Antes não havia nenhum: a chamada era `solve_hcaptcha(page)` pelado, com o
# padrão do resolvedor (30 s por chamada, teto total nenhum). Três coisas
# tornaram isso insustentável.
#
# 1) O LOGIN TEM PRAZO, ao contrário do que "sem teto" assumia. Observado
#    diretamente numa run com o desafio animado: "passou o tempo limite e o eCAC
#    fechou o captcha". Sem teto, a automação segue resolvendo um desafio que já
#    morreu na tela.
#
# 2) `_solve_bola` se RECUSA a rodar sem deadline, de propósito — captura os
#    quadros antes de qualquer chamada, e sem prazo isso vira consumo aberto.
#    Como o desafio animado aparece TAMBÉM no login (confirmado em 08/09/2026),
#    sem orçamento aqui ele não era nem tentado.
#
# 3) O 408 do SSO. O passo `authorize?...govbr_recupera_certificadox509` pede o
#    certificado durante o handshake TLS; uma resolução que se estende sem teto
#    deixa a requisição pendurada, e a mensagem do 408 é literalmente "Your
#    browser didn't send a complete request in time".
#
# 120 s, MAIOR que o da representação de propósito: aqui não existe o relógio do
# portal, que lá limita tudo a ~70 s. É essa folga que permite ao resolvedor
# animado usar a janela de captura longa sem apertar nada — na representação ela
# mal cabe.
#
# Teto TOTAL, dividido entre as tentativas, e não por tentativa: com 3 tentativas
# de 120 s cada o pior caso passaria de seis minutos. O que cada tentativa recebe
# é o que SOBROU.
TIMEOUT_GEMINI_LOGIN_MS = 20_000
# 09/09/2026: os orcamentos TOTAIS subiram junto com os tetos por chamada.
#
# Aumentar o teto por chamada sem aumentar o total nao adianta nada: o
# `timeout_efetivo_ms()` e `min(teto, restante)`, entao o total corta antes e o
# teto vira enfeite. Era o caso do captcha da representacao, com teto de 40s
# dentro de um orcamento de 25s.
#
# O que justifica a folga: dos 30 erros do Gemini medidos no dia, 26 eram teto
# NOSSO — 9 `504 DEADLINE_EXCEEDED` ("o prazo que voce me deu expirou"), 12
# `ReadTimeout` e 5 `400` por prazo abaixo do minimo. Apertar o relogio nao
# economizava tempo: gerava falha, e falha custa a rodada inteira.
#
# Decisao do Jean, explicita: "foda-se o orcamento". Vale onde nao ha teto
# fisico — o login subiu de 120s para 300s sem cerimonia.
#
# Na REPRESENTACAO ha teto, e ele e medido: a representacao confirmada mais
# demorada ja observada levou 70,3s depois do clique em Representar
# (`MAIOR_REPRESENTACAO_CONFIRMADA_S`, em tests/). Orcamento maior que isso nao
# compra chance nenhuma — gasta tempo num desafio que o portal ja abandonou. Os
# valores daqui ficam com folga de 10s abaixo dele, que e a guarda que a suite
# ja cobrava e me impediu de exagerar.
DEADLINE_CAPTCHA_LOGIN_S = 300.0


def _try_solve_captcha(page, etapa: str, max_attempts: int = 3) -> bool:
    """Tenta resolver o hCaptcha até `max_attempts` vezes, dentro de um teto TOTAL.

    Move o mouse uma única vez antes de resolver para evitar detecção de automação.
    """
    fim = time.monotonic() + DEADLINE_CAPTCHA_LOGIN_S
    for tentativa in range(1, max_attempts + 1):
        restante = fim - time.monotonic()
        if restante <= 10.0:
            # Menos que isso não dá nem para a captura da animação começar; a
            # tentativa só gastaria o desafio sem chance de concluí-la.
            print(f"[{etapa}] orçamento esgotado ({restante:.0f}s restantes) — "
                  f"parando na tentativa {tentativa}.")
            break
        try:
            resultado = solve_hcaptcha(
                page,
                gemini_timeout_ms=TIMEOUT_GEMINI_LOGIN_MS,
                deadline_s=restante)
            if resultado:
                return True
            print(f"[{etapa}] tentativa {tentativa}/{max_attempts}: solver retornou False "
                  f"({fim - time.monotonic():.0f}s restantes).")
        except Exception as e:
            print(f"[{etapa}] tentativa {tentativa}/{max_attempts}: "
                  f"{type(e).__name__}")
    return False


def _segurar_para_print(page) -> None:
    """Segura a janela para alguem ver e fotografar a tela.

    Nao estoura nunca: isto e conveniencia de diagnostico, e falhar
    aqui nao pode mudar o desfecho de um login que ja falhou.
    """
    try:
        segundos = float(os.getenv(VAR_PAUSA, "0") or 0)
    except (TypeError, ValueError):
        return
    if segundos <= 0 or page is None:
        return
    segundos = min(segundos, TETO_PAUSA_S)
    print(f"  -> segurando a janela por {segundos:.0f}s para print. "
          f"Defina {VAR_PAUSA}=0 para desligar.")
    try:
        # `wait_for_timeout` e nao `time.sleep`: mantem o loop do
        # Playwright vivo, entao a pagina segue desenhada em vez de
        # congelar.
        page.wait_for_timeout(segundos * 1000)
    except Exception:
        try:
            time.sleep(segundos)
        except Exception:
            pass


# Quanto segurar a janela aberta antes de fechar, em segundos.
#
# Pedido do Jean em 19/10/2026: quando o gov.br recusa por limite de
# dispositivos, a tarja com a mensagem aparece na tela e o navegador
# fechava instantaneamente — ninguem conseguia ver nem fotografar o que
# o portal tinha dito.
#
# ZERO por padrao, entao nada muda para quem nao pedir. O contencioso
# roda em outro processo e so le isto se alguem definir a variavel la.
#
# Vale so no caminho da RECUSA por limite: ali o login JA falhou e nao
# ha sessao estabelecida, entao segurar a janela nao prende dispositivo
# na conta gov.br. Em caminho de sucesso seria diferente, e por isso a
# pausa nao e ligada por padrao em `_abortar`.
VAR_PAUSA = "GOVBR_PAUSA_LIMITE_S"

# Teto. Pausa longa demais vira run pendurada, e run pendurada e
# justamente o que produz dispositivo preso.
TETO_PAUSA_S = 60.0


def _abortar(p, context, pausar=False, page=None):
    """Fecha o navegador e ENCERRA o Playwright antes de desistir do login.

    Sem isso, o loop de eventos do Playwright continua rodando nesta thread e a
    tentativa seguinte falha com:
        "It looks like you are using Playwright Sync API inside the asyncio loop."
    (o patchright checa asyncio.get_running_loop() ao iniciar). Também evita
    deixar janelas do Chrome órfãs a cada tentativa.

    Sempre retorna None, para uso direto em `return _abortar(p, context)`.

    -------------------------------------------------------------------
    A PAUSA MORA AQUI DENTRO, e isso e de proposito

    A primeira versao pausava ANTES de chamar esta funcao. A sessao do
    Save Process apontou o buraco: se o processo morrer no meio da
    pausa, o fechamento nao acontece e sobra janela orfa — que e
    exatamente a causa que esse time passou o dia 30/09 caçando.

    Dentro de `_abortar`, com `finally`, pausar e fechar viram a mesma
    operacao: nao ha caminho que pause sem fechar depois. Contra
    `taskkill /F` nenhum `finally` ajuda, e por isso o teto e curto.
    """
    try:
        if pausar:
            _segurar_para_print(page)
    finally:
        try:
            if context is not None:
                context.close()
        except Exception:
            pass
    try:
        if p is not None:
            p.stop()
    except Exception:
        pass
    return None


def _sair_antes_de_desistir(ao_descartar_sessao, logado, p, context, page):
    """Chama o gancho de saida, se houver um e se o login tiver passado.

    Em funcao propria e nao em linha no `except` por causa do
    `test_falha_inesperada_continua_abortando`, que exige o `_abortar`
    ADJACENTE ao `except Exception`. A exigencia e boa: o que protege o
    event loop nao pode ir afastando do erro que o dispara conforme
    alguem acrescenta tratamento no meio. Quem cresce e esta funcao.

    Nunca levanta. Falha ao sair nao pode esconder a falha original, e
    nao pode impedir o `_abortar` que vem depois.
    """
    if not (logado and ao_descartar_sessao is not None):
        return
    try:
        ao_descartar_sessao((p, context, page))
    except Exception as falha:  # noqa: BLE001
        # SO o tipo. A mensagem do portal carrega CNPJ e nome de
        # certificado, e o log desta biblioteca vai para fora —
        # `test_nenhum_log_interpola_a_excecao_capturada` guarda isso, e
        # eu passei por cima dele hoje por nao rodar a suite.
        print("  [aviso] falha ao sair com seguranca antes de desistir: "
              + type(falha).__name__)


def _ja_logado(page) -> bool:
    """Retorna True se o usuário está realmente autenticado (avatar visível no portal)."""
    try:
        return page.locator('#avatar-dropdown-trigger').count() > 0
    except Exception:
        return False


# O driver do patchright não pode morrer por uma aba que fechou.
#
# RUN-5d92fe06 (15/09/2026), ALEX ROCHA, 2º processo, e RUN-42bd82ab
# (14/09/2026), BAUMGARTEN, 36º processo — as duas no download da cópia
# integral, com a mesma assinatura:
#
#     node:internal/process/promises:394  triggerUncaughtException
#     ProtocolError: Protocol error (Network.setCacheDisabled):
#         Internal server error, session closed.
#     at CRNetworkManager._forEachSession / setRequestInterception
#
# O e-CAC entrega a cópia abrindo outra aba em alguns processos (ver
# `eprocesso._baixar` no rpa-consulta-contencioso). O driver configura a aba
# nova, ela fecha antes, e `_forEachSession` só engole "session closed" das
# sessões SECUNDÁRIAS — a da aba principal rejeita sem ninguém esperando. O
# Node 24 encerra o processo em rejeição não tratada, e o Chrome vai junto:
# "Connection closed while reading from the driver" em tudo que vem depois.
#
# O código é o mesmo no patchright 1.60.1 e no 1.62.3 (o mais novo em
# 15/09/2026): atualizar não conserta. `--unhandled-rejections=warn` faz a
# rejeição virar aviso. A sessão de que ela reclama já fechou, e não há ninguém
# esperando a promise: nada fica pendurado. Medido no node.exe do patchright:
# sem a opção o processo morre; com ela, segue.
#
# Via `NODE_OPTIONS`, porque o patchright sobe o driver com `os.environ.copy()`
# (`_impl/_driver.get_driver_env`).
OPCAO_NODE_REJEICAO_NAO_TRATADA = "--unhandled-rejections=warn"


def _driver_sobrevive_a_rejeicao_nao_tratada() -> None:
    """Acrescenta a opção ao `NODE_OPTIONS` do processo, sem perder o que já houver."""
    atual = os.environ.get("NODE_OPTIONS", "")
    if "--unhandled-rejections" in atual:
        return
    os.environ["NODE_OPTIONS"] = f"{atual} {OPCAO_NODE_REJEICAO_NAO_TRATADA}".strip()


# Popups da home: barra de cookies e tour de boas-vindas.
#
# Até 15/09/2026 cada um tinha uma espera fixa e em sequência: 5 s pelos
# cookies, depois 4 s pelo tutorial. Nas runs de 13 e 14/09 os dois fecharam
# sempre. Na RUN-72904844 (15/09, VM do Jurídico, primeira run da v49, logo
# depois de o agente instalar as dependências da versão nova) nenhum dos dois
# apareceu dentro das esperas, o log não trouxe "[popup]" nenhum, e o Jean
# encontrou a tela parada com os dois abertos e fechou à mão.
#
# Agora: espera o `load` da página e vigia os DOIS ao mesmo tempo até
# `TETO_POPUPS_S`, fechando cada um quando aparecer. Sai assim que os dois
# foram fechados, que é o caso de toda run medida. O teto só é pago inteiro
# numa home que não mostrou um deles.
SELETOR_ACEITAR_COOKIES = 'button.br-button.primary.small[aria-label="Aceitar"]'
SELETOR_PULAR_TUTORIAL = 'a.skip-tutorial-modal'
TETO_POPUPS_S = 20.0
# Fechado um, quanto esperar pelo outro. A função também roda depois de um
# recarregamento e de um clique interceptado, quando um dos dois pode já não
# voltar (o aceite de cookies fica no perfil): ali o teto inteiro seria espera
# à toa.
ESPERA_PELO_OUTRO_POPUP_S = 6.0


def _fechar_popups_iniciais(page, teto_s: float = TETO_POPUPS_S) -> None:
    """Fecha os popups que o portal exibe ao abrir: barra de cookies e tour de boas-vindas.

    1) Cookiebar — clica em "Aceitar".
    2) Tour de boas-vindas ("Primeira vez no Portal de Serviços?") — "Pular Tutorial".

    Tudo é best-effort: a ausência de qualquer popup não é erro.
    """
    try:
        page.wait_for_load_state("load", timeout=int(teto_s * 1000))
    except Exception:  # noqa: BLE001, S110 — load lento não impede a vigia
        pass

    pendentes = {
        "cookies": (SELETOR_ACEITAR_COOKIES, "[popup] Cookies aceitos."),
        "tutorial": (SELETOR_PULAR_TUTORIAL, "[popup] Tutorial pulado."),
    }
    fim = time.monotonic() + teto_s
    while pendentes and time.monotonic() < fim:
        for nome, (seletor, aviso) in list(pendentes.items()):
            try:
                alvo = page.locator(seletor).first
                if alvo.is_visible():
                    alvo.click(timeout=3_000)
                    print(aviso)
                    del pendentes[nome]
                    fim = min(fim, time.monotonic() + ESPERA_PELO_OUTRO_POPUP_S)
            except Exception:  # noqa: BLE001, S110 — some e volta enquanto anima
                pass
        if pendentes:
            try:
                page.wait_for_timeout(500)
            except Exception:  # noqa: BLE001
                return
    if pendentes:
        print(f"[popup] Não apareceram em {teto_s:.0f}s: {', '.join(pendentes)}.")


# Páginas de erro do SSO, pelo TÍTULO que o servidor devolve. São telas cruas
# do servidor, sem nada do portal — nenhum seletor que a automação espera existe
# nelas, então ela fica esperando um elemento que nunca vai aparecer, até o
# timeout, e o log só mostra "aguardando redirecionamento" repetido.
#
# Relatado pelo Jean em 08/09/2026 como recorrente, junto com 404 e 403.
#
# O 408 tem causa provável conhecida, e vale registrar: o passo
# `authorize?...govbr_recupera_certificadox509` pede o certificado do cliente
# DURANTE o handshake TLS. Enquanto o diálogo "Selecione um certificado" fica
# aberto esperando alguém clicar, a requisição não se completa — e a mensagem do
# 408 é literalmente "Your browser didn't send a complete request in time". Se
# for isso, o 408 é sintoma do diálogo, e some quando ele for fechado sozinho.
_ERROS_HTTP_DO_SSO = (
    ("408", "request time-out", "request timeout"),
    ("403", "forbidden", "acesso negado"),
    # "portal nao encontrado" e a pagina 404 ESTILIZADA do portal — com o
    # titulo da marca, nao "404 Not Found". Ver `pagina_de_erro_http`.
    ("404", "not found", "página não encontrada", "portal não encontrado"),
    ("502", "bad gateway"),
    ("503", "service unavailable"),
    ("504", "gateway time-out", "gateway timeout"),
)


def pagina_de_erro_http(page, inspecionar_corpo: bool = False) -> str:
    """Devolve o código do erro se a tela for uma página de erro crua do SSO.

    Só o CÓDIGO sai daqui — nunca o corpo da página, que pode carregar
    identificadores do fluxo OAuth (`state`, `nonce`, e em algumas etapas o
    documento do contribuinte).

    Devolve "" quando não é página de erro.
    """
    try:
        titulo = (page.title() or "").lower()
    except Exception:  # noqa: BLE001
        return ""

    if titulo and len(titulo) <= 120:
        for codigo, *marcas in _ERROS_HTTP_DO_SSO:
            if codigo in titulo or any(m in titulo for m in marcas):
                return codigo

    # SEM título: o corpo decide, e só nesse caso.
    #
    # Página sem `<title>` faz o Chrome usar a URL como nome da aba, e
    # `page.title()` volta vazia. Era descartado aqui mesmo, antes de olhar
    # qualquer coisa — e "404" e "not found" já estavam na lista de marcas há
    # semanas, sem nunca terem chance de casar.
    #
    # Capturado em print pelo Jean em 10/09/2026, run 90ef18c4, DURANTE o
    # login: `servicos.receitafederal.gov.br/home` respondendo
    #
    #     404 Not Found
    #     The requested URL was not found.
    #
    # com a aba nomeada pela URL. Este `/home` nao e nosso — `SERVICOS_RF_URL`
    # termina em `/`; e o proprio portal que redireciona para la depois do
    # certificado, e a rota nao existe. Sem deteccao, o laco gastava os 60s.
    #
    # O limite de tamanho e o que torna a inspecao segura: pagina de erro crua
    # tem duas linhas. Portal de verdade tem menus, rodape e marca — nao passa
    # nem perto. E continua saindo so o CODIGO, nunca o corpo.
    # TERCEIRA variante do 404 num dia. As duas primeiras foram resolvidas por
    # URL e por corpo-sem-titulo; esta tem URL limpa (a raiz do portal) E
    # titulo de verdade — "Portal de Servicos Digitais da Receita Federal" —,
    # e so o corpo denuncia:
    #
    #     Portal nao encontrado
    #     Talvez voce tenha se equivocado ao digitar o endereco URL...
    #
    # E a pagina 404 ESTILIZADA do portal, com cabecalho e marca. Por isso o
    # corpo deixa de ser consultado apenas quando falta titulo.
    #
    # Continua opcional: ler o corpo custa uma ida ao navegador, e quem chama
    # num laco de 60 iteracoes decide a frequencia — o mesmo cuidado que
    # `_limite_de_dispositivos` ja recebe ali (`if _seg % 3 == 0`).
    if titulo and not inspecionar_corpo:
        return ""
    try:
        corpo = (page.inner_text("body", timeout=2_000) or "").strip().lower()
    except Exception:  # noqa: BLE001
        return ""
    if len(corpo) > 300:
        return ""
    for codigo, *marcas in _ERROS_HTTP_DO_SSO:
        if codigo in corpo or any(m in corpo for m in marcas):
            return codigo
    return ""


# A tela de excecao do ASP.NET, servida pela PROPRIA Receita.
#
# «Development Mode» aparece porque a aplicacao deles esta servindo
# pagina de framework em producao. Nao e algo que a gente controle; o
# que a gente controla e NOMEAR o que aconteceu, em vez de reportar
# «botao nao encontrado» e mandar quem le investigar seletor.
_MARCAS_ERRO_APP_RF = (
    "an error occurred while processing your request",
    "ocorreu um erro ao processar sua solicita",
)

_RE_REQUEST_ID = _re.compile(
    r"request\s*id[:\s]+([0-9a-f][0-9a-f\-]{8,80})", _re.I)


def erro_da_aplicacao_rf(page) -> str:
    """O Request ID quando a aplicacao da Receita estourou. Ou "".

    Devolve o identificador do erro DELES -- o numero que abre chamado --
    e nada mais. O corpo nao sai, e a URL muito menos: nesta etapa ela
    carrega o `code` do OAuth, que e credencial de uso unico.

    Quando a tela e de erro mas o id nao aparece, devolve "sem-id": a
    ausencia do numero nao pode virar «nao houve erro».
    """
    try:
        corpo = (page.inner_text("body", timeout=2_000) or "").strip()
    except Exception:  # noqa: BLE001
        return ""
    baixo = corpo.lower()
    if not any(m in baixo for m in _MARCAS_ERRO_APP_RF):
        return ""
    achado = _RE_REQUEST_ID.search(corpo)
    return achado.group(1) if achado else "sem-id"


def sessao_derrubada_pelo_portal(page) -> str:
    """O portal descartou a sessao do certificado e disse o codigo. Ou "".

    Le a URL, nao a pagina. Quando o certificado nao e apresentado, o portal
    manda o navegador para

        servicos.receitafederal.gov.br/?logoutCertificadoDigital=1&codErro=30002

    e essa URL nao existe — a tela e um "404 Not Found" cru. `pagina_de_erro_http`
    nao pega: ela le o TITULO procurando erro do SSO, e aqui o host e o certo e
    o titulo e generico. Resultado: o laco de redirecionamento gastava os 60s
    perguntando a um 404 se ele ja virou portal.

    Capturado em print pelo Jean em 10/09/2026, run aa762acf, com
    `[cert-dialog] Janela nao apareceu.` quarenta linhas acima — o dialogo do
    certificado nunca abriu, entao nao havia o que apresentar.

    Recarregar nao resolve: a URL 404 continua 404. O que resolve e refazer a
    entrada pelo gov.br, que e o que a tentativa seguinte do laco do
    certificado ja faz — ela so precisava ser alcancada sessenta segundos
    antes.

    So o CODIGO sai daqui, pelo mesmo motivo de `pagina_de_erro_http`: a query
    string carrega identificadores do fluxo OAuth.
    """
    try:
        url = page.url or ""
    except Exception:  # noqa: BLE001
        return ""
    if "logoutcertificadodigital" not in url.lower():
        return ""
    achado = re.search(r"codErro=(\w{1,12})", url, re.I)
    return achado.group(1) if achado else "sem-codigo"


def _acesso_bloqueado(page) -> bool:
    """Detecta a mensagem de bloqueio por comportamento automatizado."""
    try:
        return page.locator("p:has-text('acesso foi bloqueado')").count() > 0
    except Exception:
        return False


def _recuperar_acesso_bloqueado(page) -> bool:
    """Volta à página anterior, re-clica 'Entrar com gov.br' e resolve captcha se aparecer.

    Retorna True se a recuperação foi concluída (captcha resolvido ou ausente).
    """
    print("[bloqueado] Mensagem de acesso bloqueado detectada. Retornando...")
    try:
        page.go_back(wait_until="domcontentloaded", timeout=15_000)
    except Exception as e:
        print(f"[bloqueado] go_back falhou ({type(e).__name__}). "
              "Recarregando URL de login...")
        try:
            page.goto(SERVICOS_RF_URL, wait_until="domcontentloaded", timeout=30_000)
        except Exception:
            pass

    print("[bloqueado] Re-clicando 'Entrar com gov.br'...")
    if not _clicar_entrar_govbr(page):
        print("[bloqueado] Botão 'Entrar com gov.br' não encontrado após go_back.")
        return False
    try:
        page.wait_for_load_state("domcontentloaded", timeout=20_000)
    except Exception:  # noqa: BLE001, S110 — a espera de load é best-effort
        pass

    return _try_solve_captcha(page, "captcha-pos-bloqueado")


# ---------------------------------------------------------------------------
# Representação de CNPJ
# ---------------------------------------------------------------------------

def _normalizar_cnpj(valor: str) -> str:
    """Remove formatação e retorna 14 dígitos."""
    return re.sub(r"\D", "", str(valor)).zfill(14)


# ──────────────────────────────────────────────────────────────────────────────
# Representação de perfil — pós-condição e intervenção humana
# ──────────────────────────────────────────────────────────────────────────────
#
# CLICAR EM "Representar" NÃO É SUCESSO. Numa execução real o portal apresentou
# um SEGUNDO captcha logo após o clique; o perfil não trocou, o código registrou
# "Representação enviada", seguiu adiante, não conseguiu capturar token e a API
# respondeu 401 — a planilha saiu só com cabeçalhos.
#
# A pós-condição vem do DOM observado do portal em três estados. Enquanto a
# sessão é pessoal — inclusive DURANTE o captcha — não existe `representacao-atual`.
# Ela só aparece quando a representação vigora, e traz dentro o documento
# representado. Por isso a prova é a presença DESSE elemento com o documento
# certo, e não avatar visível, modal fechado, clique realizado ou token obtido.
#
# Seletores deliberadamente semânticos. `_ngcontent-*`/`_nghost-*` são gerados
# pelo Angular a cada build e não são contrato de coisa alguma.
SEL_REPRESENTACAO_ATUAL = "representacao-atual"
SEL_DOCUMENTO_REPRESENTADO = "representacao-atual .ni-representacao"
SEL_PAPEL_REPRESENTACAO = "#avatar-dropdown-trigger .papel-representacao"

PAPEL_ESPERADO = "procurador"

# ALLOWLIST — política DESTE fluxo, não do resolvedor.
#
# Numa execução real o portal apresentou um `cartao_animal` ao representar. O
# solver tentou: 3 rodadas, 12 capturas de frame, chamadas ao modelo — e
# terminou em intervenção humana do mesmo jeito. Formato que exige animação e
# leitura de cartas não é o que se quer tentar no meio de um login com prazo.
#
# Allowlist, não denylist: um formato NOVO do portal cai automaticamente no
# caminho humano, em vez de ser tentado só porque ninguém o proibiu ainda. O
# mesmo vale para `desconhecido`, que é o que a classificação devolve quando
# não consegue decidir.
#
# Isto NÃO remove suporte a nada no ResolvedorCaptcha: `cartao_animal` e
# `imagem` seguem resolvíveis por outros consumidores e pelo captcha do login.
# SOMENTE grade 3x3 normal — 9 tiles reais — é resolvida automaticamente aqui.
#
# `grade_fused` saiu depois de uma execução no QA em que ele foi classificado
# CORRETAMENTE e mesmo assim seguiu para o solver, que passou a chamar o modelo
# repetidamente. Não é caso de melhorar a heurística: o pedido é que qualquer
# formato que não seja a grade normal vá para o humano.
#
# Formato novo, futuro ou `desconhecido` cai fora dela por construção — nunca
# por esquecimento. Cada entrada precisa ser posta aqui A MÃO, derrubando o gate
# em tests/test_representacao_captcha.py.
#
# Isto NÃO remove suporte a nada no ResolvedorCaptcha: `grade_fused`,
# `cartao_animal` e `imagem` seguem resolvíveis por outros consumidores e pelo
# captcha do login. A restrição é da representação no Serviços RF.
#
# `bola_em_movimento` ENTROU em 04/09/2026, e é a primeira adição desde que a
# tupla foi fechada. Três coisas mudaram desde então:
#
#  1. O formato aparece AQUI, na hora de setar o CNPJ — observado diretamente
#     pelo Jean, não inferido. Sem entrar na allowlist, toda representação que
#     receber a bola vai para intervenção humana, que é exatamente o custo que
#     este trabalho existe para eliminar.
#  2. O tipo passou a EXISTIR. Até hoje `bola_em_movimento` não era vocabulário
#     de nenhuma das duas bibliotecas: a área é uma imagem única e quadrada,
#     então o fallback geométrico a classificava `grade_fused` e ela seguia para
#     um resolvedor que olha UM quadro — incapaz, por construção, de resolver um
#     desafio cuja resposta só existe na sequência.
#  3. O motivo pelo qual `grade_fused` saiu daqui — "seguiu para o solver, que
#     passou a chamar o modelo repetidamente" — era um laço sem teto: as rodadas
#     internas dos resolvedores não checavam o orçamento, só a cadeia de modelos
#     checava. Isso foi corrigido no ResolvedorCaptcha; `_solve_bola` para na
#     rodada em que o orçamento acaba, e se RECUSA a rodar sem deadline.
#
# DEIXOU DE SER ALLOWLIST EM 04/09/2026: agora TENTA TODO desafio.
#
# Decisão do Jean, depois da RUN-4ef0d17d, e ele já tinha pedido `grade_fused`
# de volta antes — foi julgamento meu mantê-lo fora, e estava errado. O que a
# run mostrou:
#
#     20:07:54.038  [cnpj] Clicando em Representar...
#     20:08:00.115  [captcha] Tipo: grade fused (0 tiles, 520x402px ratio=1.29)
#     20:08:00.115  [cnpj] Desafio requer validação manual | tipo=grade_fused
#
# Seis segundos entre pedir a representação e desistir, com ZERO chamada ao
# modelo. A empresa foi para pendência humana sem que nada fosse tentado.
#
# O raciocínio original da allowlist — "formato novo cai no caminho humano por
# construção, nunca por esquecimento" — protegia contra um custo que não existe
# mais. Ele nasceu de uma run em que `grade_fused` "passou a chamar o modelo
# repetidamente", e isso era um laço sem teto: as rodadas internas dos
# resolvedores não checavam o orçamento, só a cadeia de modelos checava. Com o
# teto por rodada corrigido no ResolvedorCaptcha e o orçamento POR TIPO abaixo,
# uma tentativa que não dá certo custa segundos limitados e termina no mesmo
# lugar em que teria terminado sem tentar: no humano.
#
# Ou seja: o que a allowlist comprava era evitar gasto; o que ela custava era
# desistir sem tentar. Depois do conserto do laço, o preço ficou maior que o
# benefício.
#
# `TIPO_NENHUM` fica fora porque não há desafio para resolver — não é política,
# é ausência de objeto. A intervenção humana continua existindo, e é para onde
# vai quem o resolvedor TENTOU e não conseguiu.
TIPOS_AUTOMATICOS_REPRESENTACAO = (TIPO_GRADE, TIPO_GRADE_FUSED, TIPO_BOLA,
                                   TIPO_CARTAO_ANIMAL, TIPO_IMAGEM,
                                   TIPO_DESCONHECIDO)

# Janela curta para o SPA refletir a troca antes de concluirmos que ela não
# ocorreu. Curta de propósito: quando há captcha, esperar mais não muda nada.
ESPERA_POS_CONDICAO_S = 8.0
INTERVALO_POS_CONDICAO_S = 0.5

# Mensagem de erro da representação. A CLASSE é o contrato; o texto, não — ele
# muda e pode passar a carregar informação de quem se tenta representar.
SEL_MENSAGEM_ERRO_REPRESENTACAO = ".mensagemErro"

# Uma tentativa é a OPERAÇÃO inteira: formulário, envio, desfecho e captcha.
MAX_TENTATIVAS_REPRESENTACAO = 3

# Quantas RECUSAS bastam para desistir, sem gastar as três tentativas.
#
# Recusa não é ausência de resposta: o portal respondeu, e respondeu não. As
# três tentativas existem para o caso de ele NÃO responder — outra coisa, com
# outro motivo. Duas recusas seguidas indicam que a resposta é a resposta, e a
# terceira paga mais 31 s de intervalo e mais um captcha para ouvir de novo.
#
# Duas, e não uma, porque não há medição dizendo que recusa nunca é transitória.
# Enquanto não houver, a segunda tentativa é o preço de não decidir por dedução.
# Se um dia se medir que a primeira recusa nunca reverte, isto vira 1.
#
# O critério é a CONTAGEM, e não o texto da mensagem: `_erro_representacao_visivel`
# não lê a frase de propósito — ela muda com o tempo e pode carregar informação
# de quem se tenta representar. Contar recusas respeita essa decisão.
RECUSAS_PARA_DESISTIR = 2

# O portal pediu "pelo menos 30 segundos". Margem mínima e determinística: não
# há jitter nem randomização — isto é respeito ao throttle observado, não
# técnica para parecer outra coisa.
COOLDOWN_ERRO_REPRESENTACAO_S = 31.0

# Orçamento de tempo do captcha DA REPRESENTAÇÃO. O padrão do resolvedor (30 s
# por chamada, sem teto total) é o certo para o captcha de login e caro demais
# aqui: numa execução real dois timeouts consecutivos consumiram mais de um
# minuto, e o portal recusou a representação em seguida.
TIMEOUT_GEMINI_REPRESENTACAO_MS = 10_000
# 59 s desde 15/09/2026, decisão do Jean. RUN-74516863, ALEX ROCHA, grade de
# pontos: a 1ª rodada começou 11 s depois de o desafio aparecer, o Astra
# respondeu, o portal trocou o desafio, e a 2ª rodada teve resposta de confiança
# baixa com 8,2 s no relógio — abaixo dos 10 s mínimos para perguntar de novo.
# "Captcha não resolvido a tempo" por quatro segundos. Subiu junto com
# `DEADLINE_MAX_COM_PROGRESSO_S`, para o bônus do segundo desafio continuar em 10 s.
DEADLINE_CAPTCHA_REPRESENTACAO_S = 59.0

# Orçamento da BOLA, separado — e MEDIDO, ao contrário do de cima.
#
# Este formato não tem como caber nos 25 s da grade: a resposta só existe na
# sequência, então há uma captura de 14 quadros a 0,5 s (7 s) ANTES da primeira
# chamada ao modelo. O que sobraria para o Gemini seriam 18 s, e é pouco pela
# medida abaixo.
#
# Medido em 04/09/2026 contra as 3 amostras arquivadas, com o prompt de grade
# que foi para produção (testar_portado.py, 3/3 com eliminação fechada, nome
# certo e célula certa):
#
#     preparo 0,6-0,8 s   |   Gemini 5,4 s / 6,5 s / 9,6 s
#
# Os 9,6 s são o motivo do teto por chamada ser 14 s e não os 10 s da grade: a
# chamada mais lenta das três passou a 400 ms do teto antigo. Num dia um pouco
# pior ela morre por timeout e a rodada inteira se perde — não porque o modelo
# errou, mas porque o teto nunca tinha sido medido com este prompt.
#
# A UNIDADE DE CUSTO É A RODADA, E O DESAFIO TEM DUAS.
#
# O hCaptcha faz duas rodadas por desafio, e a segunda traz animais e trajetória
# NOVOS — ou seja, ela paga outra captura de 7 s inteira. O primeiro valor posto
# aqui foi 35 s, dimensionado para UMA rodada mais uma retentativa de chamada.
# Essa conta não descreve o problema, e a RUN-0ee6428b (dev, 04/09/2026) mostrou
# como ela falha — cronometrada, não estimada:
#
#     19:50:27.441  === Iteração 1/6 ===
#     19:50:33.067  Rodada 1/2 — capturando animação...      (+5,6 s)
#     19:50:50.214  Clicado em 'galinha' célula=(3,13)       (+17,1 s)  ACERTOU
#     19:50:52.424  Rodada 2/2 — capturando animação...      (+2,2 s)
#     19:51:05.015  orçamento de tempo esgotado
#     19:51:07.361  [cnpj] Validação manual necessária.      (total 37,6 s)
#
# A rodada 1 acertou com confidence=high. A rodada 2 entrou com ~7 s de
# orçamento, `timeout_efetivo = min(14 s, restante)` virou 7 s, e duas das três
# latências medidas não cabem nisso: o modelo nem chegou a responder. Visto da
# tela, "acertou a primeira leva e fechou sozinho".
#
# Os 5,6 s de ABERTURA E CLASSIFICAÇÃO antes da rodada 1 são a parcela que a
# conta original esquecia — o relógio do deadline começa na entrada do
# `solve_hcaptcha`, não na primeira captura.
#
#     abertura 5,6 + 2 x (rodada de ~19,3 s)      = 44,3 s   observado
#     idem, com o Gemini na pior latência medida  = 47,4 s
#
# 60 s cobrem esse pior caso com 12,6 s de folga — escolha do Jean, e ela chega
# a 1,4 s de cobrir até o cenário seguinte: duas rodadas MAIS uma chamada que
# estoura os 14 s (61,4 s). Na prática só esse último caso ainda termina em
# intervenção humana.
#
# BARATEAR A CAPTURA foi considerado e descartado, não esquecido: o ciclo da
# animação é ~9,9 s, então cortar a captura para ~5 s veria metade dele. A bola
# PAUSA sobre cada animal; ver metade do ciclo é arriscar não ver onde ela
# passou. Invalidaria a medida de 3/3 e provavelmente pioraria o acerto. Com o
# limite do portal medido abaixo, não é necessário.
#
# LIMITE SUPERIOR — agora MEDIDO, e a anedota que estava aqui era errada.
# Levantamento do histórico de dev, intervalo entre "Clicando em Representar" e
# o primeiro desfecho:
#
#     confirmado           n=11   min 10,4 s   média 22,3 s   MÁX 70,3 s
#     recusado pelo portal n= 5   min  5,0 s   média 47,6 s   máx 96,8 s
#
# Existe representação ACEITA 70,3 s depois do clique, então o "pouco mais de um
# minuto" que este comentário citava subestimava o portal. E a recusa mais
# rápida veio em 5,0 s: se demora fosse o gatilho, não haveria recusa em cinco
# segundos — a recusa é sobre procuração/permissão, não sobre tempo. O caso
# anedótico original juntou duas coisas independentes.
#
# Amostra pequena (11 e 5, tudo de dev) e o 70,3 s é caso único. 60 s ficam
# 10,3 s abaixo dele — margem menor do que eu escolheria sozinho, e o sinal de
# que passou do ponto é específico: representação recusada DEPOIS de
# "Representação enviada", não falha durante a resolução do captcha.
#
# Vale SÓ para este tipo. `_orcamento_do_captcha` devolve isto apenas quando
# `tipo == TIPO_BOLA`; a grade 3x3, que roda todo dia, segue nos 25 s / 10 s.
TIMEOUT_GEMINI_BOLA_MS = 14_000

# 08/09/2026: este valor CAIU de 60 s para 40 s, e isso é conserto, não recuo.
#
# Com 60 s ele era igual ao teto duro `DEADLINE_MAX_COM_PROGRESSO_S`, e a
# extensão por progresso — criada justamente para o caso "resolveu a primeira
# rodada e foi cortado na segunda" — valia ZERO neste formato. A run das 15:24
# provou: classificou `bola_em_movimento` corretamente, com a versão nova
# instalada, e não ganhou um segundo.
#
# 40 s cobrem UMA rodada com folga (abertura 5,6 + captura 7 + preparo 1 +
# chamada até 14 = ~28 s), e a segunda rodada vem da extensão, até os 60 s. O
# resultado é melhor nas duas pontas:
#
#     desafio que nunca fecha rodada  ->  desiste em 40 s, não em 60
#     desafio que fecha a primeira    ->  chega aos mesmos 60 s de antes
# 08/09/2026, segunda mudança do dia: 40 s -> 58 s.
#
# A captura passou a ser PROGRESSIVA — rodada 1 com 7 s, rodada 2 com 15 s — e a
# aritmética do pior caso, com os tempos medidos, é:
#
#     rodada 1   abertura 5,6 + captura 7 + preparo 1 + chamada 14 + espera 3
#                = 30,6 s
#     rodada 2   captura 15 + preparo 1 + chamada 14 + espera 3 = 33,0 s
#     total      63,6 s
#
# Com 40 s a rodada 2 nem começava, e ela é justamente a que olha o dobro do
# tempo — a única com chance no formato da abelha.
#
# A extensão por progresso NÃO ajuda aqui: ela exige uma rodada CONCLUÍDA, e no
# caso da abelha nenhuma fecha. Por isso o orçamento inicial precisa cobrir as
# duas sozinho.
#
# O CUSTO É REAL e vale dito: uma abelha que não fecha passa a gastar ~58 s por
# empresa, contra 40 s antes. Foi decisão do Jean pedir captura mais longa, e
# esse é o preço dela.
#
# 60 s desde 15/09/2026: a grade da representação subiu para 59 s (decisão do
# Jean, RUN-74516863) e este formato, mais pesado por rodada, não pode ter
# orçamento menor que ela — ver `test_bola_tem_orcamento_proprio_e_maior`. Com o teto duro
# em 69 s, a extensão por progresso passa a valer 9 s aqui (eram 7 s).
DEADLINE_CAPTCHA_BOLA_S = 60.0

# Orçamento do CLIQUE ÚNICO em imagem livre ("clique na figura diferente",
# "clique no ícone que quebra o padrão").
#
# Ele estava herdando os 25 s da grade 3x3, e a comparação não se sustenta: a
# grade responde numa chamada sobre um screenshot parado, enquanto
# `_solve_imagem` tem CINCO rodadas, cada uma com dois screenshots e uma chamada
# ao modelo. Com 25 s ele não passa da segunda — o resolvedor certo era chamado
# e cortado no meio.
#
# Medido em 08/09/2026, contra as amostras arquivadas deste formato: a chamada
# leva 5,2 a 7,9 s. Uma rodada custa ~2 s de captura + a chamada, então:
#
#     3 rodadas (o rodízio ouve os três modelos do Gemini)   ~30 s
#     4ª rodada, já no segundo provedor                      ~10 s
#
# 45 s cobrem isso. NÃO são os 60 s da bola porque aqui não há captura de
# animação — a de 7 s por rodada é o que faz a bola custar o dobro.
#
# O astra entra na 4ª rodada (ver `_gemini_call`), e com 25 s ele nunca era
# alcançado: a carta de acurácia existia e não chegava a ser jogada neste
# formato, que é justamente onde ele mediu 3/3.
#
# Teto superior continua sendo o do portal: 70,3 s é a maior representação
# CONFIRMADA no histórico. 45 s ficam 25 s abaixo.
#
# 60 s desde 15/09/2026: a grade da representação subiu para 59 s (decisão do
# Jean, RUN-74516863) e este formato, mais pesado por rodada, não pode ter
# orçamento menor que ela — ver `test_imagem_tem_orcamento_maior_que_a_grade`. Com o teto duro
# em 69 s, a extensão por progresso passa a valer 9 s aqui (eram 7 s).
TIMEOUT_GEMINI_IMAGEM_MS = 12_000
DEADLINE_CAPTCHA_IMAGEM_S = 60.0


# TETO DURO, alcançável só com progresso comprovado.
#
# O hCaptcha faz DUAS rodadas por desafio. Um teto contado desde o início não
# sabe disso: resolve a primeira e é cortado no meio da segunda, jogando fora o
# trabalho já feito. Relatado pelo Jean em 08/09/2026 — "solucionou o primeiro,
# e depois o outro não".
#
# Aumentar o teto fixo resolveria isso e pagaria caro no caso ruim: um desafio
# que nunca fecha rodada nenhuma consumiria o teto inteiro antes de desistir.
# Por isso a extensão é CONDICIONAL — só ganha tempo quem submeteu uma rodada
# com sucesso e viu outra aparecer.
#
# 60 s ficam 10,3 s abaixo dos 70,3 s da maior representação CONFIRMADA no
# histórico de dev. É o mesmo teto da bola, e pelo mesmo motivo: é o limite do
# portal que manda, não o do resolvedor.
#
# SUBIU para 70 s em 11/09/2026. O "+5 s" que aparecia no log não era o bônus:
# a extensão soma o orçamento INTEIRO (55 s) e é cortada por este teto, então
# `min(T+60, T+110)` deixava 5 s. Cinco segundos não pagam um desafio novo —
# uma rodada resolvida custa 15 a 25 s.
#
# O que o teto de 60 produzia, medido na RUN-2c68037a, três empresas seguidas:
#
#     3 Desafio aberto | 3 Captcha resolvido | 3 Desafio ainda ativo
#     6 SegundoProvedorSemOrcamento | 3 não concluída
#
# Resolvia o primeiro desafio, o portal abria o segundo, e não havia orçamento
# para ele. Com representações de UM desafio isso não aparece — e por isso a
# média me enganou: nenhuma confirmação passou de 52 s, o que me fez concluir
# que tempo não era o gargalo. Era, no caso de dois desafios.
#
# 65 s, e não 70. Setenta seria sentar exatamente na maior representação já
# confirmada — que é o MÁXIMO OBSERVADO, não um limite garantido. O teste
# `test_o_teto_duro_respeita_o_limite_do_portal` exigia 10 s de margem e me
# barrou ao tentar; ele estava certo, e a margem foi reduzida de propósito, não
# removida.
#
# O preço de errar para cima é conhecido e caro: o portal recusa, isso vira
# `erro_portal`, e `anotarProcuracoes` marca a empresa como sem procuração —
# uma acusação falsa que sobrevive no cadastro depois da run.
#
# 65 s dobram o bônus (5 s → 10 s) e mantêm 5,3 s de margem. Se a próxima
# medição mostrar representações confirmadas acima de 70,3 s, dá para subir.
#
# SUBIU para 69 s em 15/09/2026, decisão do Jean, junto com o orçamento da
# representação (55 → 59 s). O bônus continua em 10 s e a margem até os 70,3 s
# cai para 1,3 s. A troca foi posta na mesa antes: com o teto em 65 s o bônus
# cairia para 6 s e voltaria o caso da RUN-2c68037a; com 69 s o risco é o
# portal recusar uma representação longa, que vira `perfil_recusado`. Se
# aparecer recusa de representação acima de 65 s, o culpado é este número.
DEADLINE_MAX_COM_PROGRESSO_S = 69.0


def _orcamento_do_captcha(tipo: str) -> tuple[int, float]:
    """(timeout por chamada, teto total) do tipo — cada um com a sua medida."""
    if tipo == TIPO_BOLA:
        return TIMEOUT_GEMINI_BOLA_MS, DEADLINE_CAPTCHA_BOLA_S
    if tipo == TIPO_IMAGEM:
        return TIMEOUT_GEMINI_IMAGEM_MS, DEADLINE_CAPTCHA_IMAGEM_S
    return TIMEOUT_GEMINI_REPRESENTACAO_MS, DEADLINE_CAPTCHA_REPRESENTACAO_S

# Janela para surgir QUALQUER desfecho depois de Representar. NÃO é a latência
# do perfil: o `ESPERA_POS_CONDICAO_S` de 8 s nasceu para isso e ficou governando
# uma máquina de estados maior. Numa execução real o captcha da representação só
# apareceu ~11 s depois do clique — 8 s não cobrem nem um comportamento já
# observado em produção.
ESPERA_DESFECHO_REPRESENTACAO_S = 20.0

# Quantas vezes o captcha de UMA tentativa é tratado antes de se desistir.
# Existe porque a classificação pode não se sustentar (widget que não abre): sem
# teto, "há captcha" e "tipo nenhum" se alternariam para sempre. Esgotado o
# teto com captcha ainda ativo, o desfecho é falha TÉCNICA — nunca uma nova
# submissão por cima do captcha da tentativa em curso.
MAX_TRATAMENTOS_CAPTCHA = 2

# Desfechos possíveis do clique em Representar. Vocabulário FECHADO.
DESFECHO_CONFIRMADA = "confirmada"
DESFECHO_ERRO_PORTAL = "erro_portal"
DESFECHO_BLOQUEIO_AUTOMACAO = "bloqueio_automacao"
DESFECHO_CAPTCHA = "captcha"
DESFECHO_PERFIL_OUTRO = "perfil_outro"
DESFECHO_SEM_RESPOSTA = "sem_resposta"

# Estados do perfil ativo. `outro` é observação EXPLÍCITA de representação
# errada — repetir a solicitação três vezes não a conserta.
PERFIL_CORRETO = "correto"
PERFIL_OUTRO = "outro"
PERFIL_AUSENTE = "ausente"

CONTINUAR = "continuar"
CANCELAR = "cancelar"
EXPIRADO = "expirado"


class LimiteDeDispositivosGovBr(RuntimeError):
    """O gov.br recusou a conta por excesso de dispositivos conectados.

    A tarja aparece no topo do portal, ANTES de qualquer autenticacao:

        "Voce atingiu o numero maximo de dispositivos conectados
         simultaneamente com esta conta. Saia da sua conta em um dos
         dispositivos para entrar por aqui."

    Nao adianta insistir. Nao e captcha, nao e lentidao, nao e certificado: a
    conta esta bloqueada para novas sessoes ate alguem desconectar um
    dispositivo em acesso.gov.br, ou ate as sessoes antigas expirarem sozinhas
    (~30 min). Toda tentativa nesse intervalo morre no mesmo lugar, e cada uma
    delas ainda consome um desafio de captcha e o orcamento inteiro do login.

    Por isso encerra na hora, com motivo proprio: uma empresa marcada assim e
    reprocessavel mais tarde sem trabalho manual, enquanto "falhou no login"
    exigiria alguem abrir o log para descobrir que a causa nem estava aqui.
    """


class FalhaDoResolvedorCaptcha(RuntimeError):
    """O resolvedor automático falhou TECNICAMENTE — não é caso de humano.

    Chave ausente, dependência indisponível, página morta. Mascarar isso como
    "o usuário precisa resolver o captcha" abriria uma janela que não resolve
    nada e esconderia o defeito real.
    """


class RepresentacaoNaoConfirmada(RuntimeError):
    """O portal não confirmou a representação e não há captcha para explicar.

    Mensagem constante: nem o documento solicitado nem o encontrado entram aqui.
    """


class RepresentacaoRejeitadaPeloPortal(RuntimeError):
    """O portal recusou a representação em todas as tentativas.

    Distinta de `RepresentacaoNaoConfirmada`: aqui houve recusa EXPLÍCITA e
    repetida, com o intervalo pedido cumprido entre elas. Continua sendo falha
    técnica do fluxo para quem consome — não é caso de humano nem de retry no
    runner.
    """


class BloqueioPorAutomacao(RuntimeError):
    """O portal barrou a SESSAO por parecer automatizada, ao representar.

    Nao e recusa de procuracao, e por isso nao pode virar `perfil_recusado`.
    A frase, capturada em print pelo Jean em 10/09/2026, e explicita:

        O seu acesso foi bloqueado por possuir atributos que o caracteriza
        como um acesso automatizado. Favor tentar novamente.

    Ela vem no MESMO `.mensagemErro` que a recusa de procuracao, e por isso
    era classificada como recusa. O estrago nao para na tentativa perdida:
    duas recusas viram `RepresentacaoRejeitadaPeloPortal`, o runner reporta
    `perfil_recusado`, e o Save Process marca a empresa com
    `procuracao_cancelada_em` — mandando o juridico cobrar do cliente uma
    procuracao que provavelmente esta perfeita.

    E estado da CONTA, nao da empresa: a proxima empresa bate no mesmo muro,
    gastando um login e um captcha para ouvir o mesmo. Termina a run.
    """


# Desfechos em que o login esta BOM e so a representacao nao fechou.
#
# Sao respostas do portal, nao falhas de navegador: a sessao gov.br continua de
# pe e serve a proxima empresa do mesmo certificado. Por isso a excecao leva a
# sessao anexada em vez de o navegador ser fechado — ver o `except` em `main`.
#
# `BloqueioPorAutomacao` fica DE FORA de proposito: ali a sessao e justamente o
# que o portal recusou, e reaproveita-la e insistir no que causou o bloqueio.
def _desfechos_com_sessao_viva():
    return (
        RepresentacaoNaoConfirmada,
        RepresentacaoRejeitadaPeloPortal,
        RepresentacaoRequerIntervencao,
        RepresentacaoCancelada,
        RepresentacaoExpirada,
        FalhaDoResolvedorCaptcha,
    )


class RepresentacaoRequerIntervencao(RuntimeError):
    """Há captcha na representação e ninguém pode resolvê-lo nesta execução."""


class RepresentacaoCancelada(RuntimeError):
    """A validação manual foi cancelada por quem operava."""


class RepresentacaoExpirada(RuntimeError):
    """A validação manual não foi concluída dentro do prazo."""


# Materializada aqui, depois de todas as classes existirem.
DESFECHOS_COM_SESSAO_VIVA = _desfechos_com_sessao_viva()


def _texto_do_seletor(page, seletor: str) -> str | None:
    """Texto do primeiro elemento, ou None se ele não existir/estiver ilegível."""
    try:
        loc = page.locator(seletor).first
        if loc.count() == 0:
            return None
        return loc.inner_text()
    except Exception:  # noqa: BLE001 — ausência e erro dão no mesmo: sem prova
        return None


def _estado_do_perfil(page, cnpj_alvo: str) -> str:
    """Que perfil está ativo — CORRETO, OUTRO ou AUSENTE.

    Compara internamente; nenhum dos dois documentos vai para log. `OUTRO` só
    é dito quando há representação ATIVA e ela não é a pedida: é observação
    explícita, e por isso encerra o fluxo em vez de virar mais uma tentativa.
    Ausência de sinal é `AUSENTE` — sem prova não há representação nenhuma.
    """
    documento = _texto_do_seletor(page, SEL_DOCUMENTO_REPRESENTADO)
    if documento is None or not _normalizar_cnpj(documento):
        return PERFIL_AUSENTE
    if _normalizar_cnpj(documento) != _normalizar_cnpj(cnpj_alvo):
        return PERFIL_OUTRO

    # Defesa adicional: o mesmo documento poderia estar ativo sob outro papel.
    papel = _texto_do_seletor(page, SEL_PAPEL_REPRESENTACAO)
    if papel is None:
        return PERFIL_AUSENTE
    if PAPEL_ESPERADO in " ".join(papel.split()).casefold():
        return PERFIL_CORRETO
    return PERFIL_OUTRO


def _perfil_representado(page, cnpj_alvo: str) -> bool:
    """O perfil ATIVO é o CNPJ solicitado, como Procurador?"""
    return _estado_do_perfil(page, cnpj_alvo) == PERFIL_CORRETO


def _aguardar_perfil_representado(page, cnpj_alvo: str,
                                  limite_s: float = ESPERA_POS_CONDICAO_S) -> bool:
    """Espera curta pela pós-condição. Não é retry do clique: é só latência."""
    fim = time.monotonic() + limite_s
    while True:
        if _perfil_representado(page, cnpj_alvo):
            return True
        if time.monotonic() >= fim:
            return False
        time.sleep(INTERVALO_POS_CONDICAO_S)


def _tipo_do_desafio(page) -> str:
    """Tipo do desafio atual — só INSPEÇÃO, nunca resolução.

    `TIPO_NENHUM` na indeterminação: dizer "não há desafio" leva a
    `RepresentacaoNaoConfirmada`, que é o desfecho seguro. Chutar um tipo
    poderia mandar um formato desconhecido para o caminho automático.
    """
    try:
        return detectar_tipo_captcha(page)
    except Exception:  # noqa: BLE001 — indeterminado não pode virar automático
        return TIPO_NENHUM


# Pausa curta e VARIAVEL entre acoes do formulario.
#
# O que denuncia nao e a velocidade — e a REGULARIDADE. Uma pessoa hesita, e
# hesita diferente a cada vez; um robo faz tudo no mesmo intervalo, ou em
# intervalo nenhum. Ate 10/09/2026 este formulario era preenchido inteiro em
# milissegundos: o avatar abria, o CNPJ de 14 digitos aparecia de uma vez, e
# tres cliques saiam em sequencia sem respiro.
#
# A conta foi bloqueada por atividade automatizada duas vezes naquele dia, com
# login manual passando liso na MESMA maquina e no MESMO IP — o que descarta
# conta, maquina e endereco, e deixa comportamento.
#
# Curto de proposito. Em 09/09/2026 eu tinha acabado de cortar 3min30s de
# espera morta por empresa, e devolver aquilo seria trocar um problema por
# outro. O orcamento aqui e de poucos segundos por empresa, e ele compra
# variacao, nao lentidao.
_PAUSA_MIN_S = 0.35
_PAUSA_MAX_S = 1.10
_TECLA_MIN_MS = 55
_TECLA_MAX_MS = 130


def _pausa_humana(minimo: float = _PAUSA_MIN_S, maximo: float = _PAUSA_MAX_S) -> None:
    """Hesitacao antes da proxima acao, com duracao sorteada."""
    import random
    time.sleep(random.uniform(minimo, maximo))


def _digitar_humano(campo, texto: str) -> None:
    """Uma tecla por vez, com intervalo sorteado entre elas.

    `fill()` injeta o valor inteiro num evento so — um CNPJ de 14 digitos
    aparece instantaneamente, o que nenhum teclado produz. `press_sequentially`
    emite os eventos de teclado de verdade, e o `delay` sorteado por caractere
    evita a cadencia perfeita, que e tao artificial quanto a instantanea.
    """
    import random
    try:
        campo.press_sequentially(
            texto, delay=random.randint(_TECLA_MIN_MS, _TECLA_MAX_MS))
    except Exception:  # noqa: BLE001
        # Versao antiga da API, ou campo que recusa digitacao: preencher e
        # melhor do que falhar a representacao inteira por causa da cadencia.
        campo.fill(texto)


def _preencher_formulario_representacao(page, cnpj: str) -> None:
    """Abre o avatar, preenche o identificador, escolhe Procurador e envia."""
    avatar = page.locator('#avatar-dropdown-trigger').first
    avatar.wait_for(state="visible", timeout=20_000)
    avatar.click()
    _pausa_humana()

    campo = page.locator('#input-representar-cpfcnpj').first
    campo.wait_for(state="visible", timeout=10_000)
    campo.click()
    _digitar_humano(campo, cnpj)
    _pausa_humana()

    ng_select = page.locator(
        'xpath=//*[@id="formularioRepresentacao"]/form/div/div[2]'
        '/br-select/div/div/div[1]/ng-select'
    ).first
    ng_select.wait_for(state="visible", timeout=10_000)
    ng_select.click()
    _pausa_humana()

    opcao = page.get_by_role("option", name="Procurador").first
    opcao.wait_for(state="visible", timeout=5_000)
    opcao.click()
    # Antes de ENVIAR a pausa e um pouco maior: e o ponto em que uma pessoa
    # confere o que digitou.
    _pausa_humana(0.6, 1.6)

    btn = page.locator(
        'xpath=//*[@id="formularioRepresentacao"]/form/div/button'
    ).first
    btn.wait_for(state="visible", timeout=10_000)
    btn.click()
    # Fica: é a linha que diz "solicitada" e não "enviada" — ver
    # test_o_falso_positivo_antigo_nao_existe_mais.
    print("[cnpj] Representação solicitada.")


def _erro_representacao_visivel(page) -> bool:
    """QUALQUER `.mensagemErro` visível — não só a primeira do documento.

    O contrato sempre foi "qualquer", mas o código consultava `.first`: bastava
    o portal manter um `span` oculto na frente na ordem do DOM para a mensagem
    real, logo depois, não ser vista.

    O texto NÃO é lido nem registrado: ele muda com o tempo e pode passar a
    carregar informação de quem se tenta representar. A classe é o contrato; a
    frase, não.
    """
    try:
        locator = page.locator(SEL_MENSAGEM_ERRO_REPRESENTACAO)
        for i in range(locator.count()):
            if locator.nth(i).is_visible():
                return True
        return False
    except Exception:  # noqa: BLE001 — não observar é não haver prova de erro
        return False


# A frase do bloqueio por automacao, dentro do mesmo `.mensagemErro`.
#
# Casar por trecho curto e em minusculas: o portal ja mudou a redacao antes, e
# "acesso automatizado" e o nucleo que sobrevive. Nao guardamos o texto inteiro
# em log — ele pode carregar quem se tenta representar.
_MARCA_BLOQUEIO_AUTOMACAO = "acesso automatizado"


def _erro_e_bloqueio_por_automacao(page) -> bool:
    """Le a mensagem de erro SO para separar bloqueio de recusa.

    O `_erro_representacao_visivel` decide que HA erro pela classe, e faz certo:
    a classe e o contrato. Mas QUAL erro e outra pergunta, e essa so o texto
    responde — sao desfechos opostos. Recusa de procuracao e da empresa e o
    juridico resolve; bloqueio por automacao e da sessao e a run tem de parar.
    """
    try:
        locator = page.locator(SEL_MENSAGEM_ERRO_REPRESENTACAO)
        for i in range(locator.count()):
            alvo = locator.nth(i)
            if not alvo.is_visible():
                continue
            texto = (alvo.inner_text(timeout=2_000) or "").lower()
            if _MARCA_BLOQUEIO_AUTOMACAO in texto:
                return True
    except Exception:  # noqa: BLE001 — sem prova, segue como recusa comum
        pass
    return False


def _ha_captcha(page) -> bool:
    """Inspeção barata de presença. Indeterminação = não há."""
    try:
        return bool(captcha_presente(page))
    except Exception:  # noqa: BLE001 — sem prova, segue o fluxo normal
        return False


def _aguardar_desfecho(page, cnpj_alvo: str,
                       limite_s: float = ESPERA_DESFECHO_REPRESENTACAO_S) -> str:
    """Observa os desfechos possíveis do clique em Representar, CONCORRENTEMENTE.

    Prioridade: perfil correto > erro do portal > captcha > perfil de outro >
    prazo. Perfil correto ganha de mensagem residual — quem decide a
    representação é a pós-condição. Perfil de OUTRO fica por último porque a
    troca pode estar em curso; só vale quando nada melhor apareceu na janela.

    `captcha_presente` é a inspeção BARATA; a classificação do tipo custa mais e
    acontece uma única vez, depois, quando o desfecho for CAPTCHA.

    `DESFECHO_SEM_RESPOSTA` significa "nada observável nesta janela" — e isso
    NÃO é falha definitiva: o portal pode estar processando, montando o iframe
    do captcha ou esperando a API. Tratá-lo como terminal foi o que fez a run
    de 16:56 morrer sem uma segunda tentativa.
    """
    fim = time.monotonic() + limite_s
    while True:
        estado = _estado_do_perfil(page, cnpj_alvo)
        if estado == PERFIL_CORRETO:
            return DESFECHO_CONFIRMADA
        if _erro_representacao_visivel(page):
            # Qual erro, antes de chamar de recusa.
            if _erro_e_bloqueio_por_automacao(page):
                return DESFECHO_BLOQUEIO_AUTOMACAO
            return DESFECHO_ERRO_PORTAL
        if _ha_captcha(page):
            return DESFECHO_CAPTCHA
        if time.monotonic() >= fim:
            return (DESFECHO_PERFIL_OUTRO if estado == PERFIL_OUTRO
                    else DESFECHO_SEM_RESPOSTA)
        time.sleep(INTERVALO_POS_CONDICAO_S)


def _observar_intervalo(page, cnpj_alvo: str, enviado_em: float,
                        intervalo_s: float = COOLDOWN_ERRO_REPRESENTACAO_S,
                        *, erro_ja_visto: bool = False) -> str:
    """Cumpre o intervalo desde o ÚLTIMO ENVIO SEM parar de observar.

    Contado a partir do envio, não do fim da observação: a solicitação anterior
    pode ainda estar em processamento, e clicar de novo em cima dela é dupla
    submissão. Determinístico, sem jitter — é o throttle que o portal pediu
    ("pelo menos 30 segundos"), cumprido, não disfarçado.

    E a espera NÃO é cega. A razão de existir do intervalo é justamente que a
    solicitação anterior pode ainda estar em curso; esperar para não duplicar e
    ao mesmo tempo ignorar a resposta que chega durante a espera contraria o
    próprio motivo. Observa os mesmos desfechos de `_aguardar_desfecho`, com a
    mesma prioridade — antes só o perfil correto era percebido, e um captcha que
    surgisse no meio do intervalo passava despercebido.

    Devolve o desfecho observado, ou `DESFECHO_SEM_RESPOSTA` se o intervalo
    acabar sem nada. Volta imediatamente quando o intervalo já passou.

    `erro_ja_visto` existe porque a mensagem de recusa PERMANECE na tela: sem
    isso, esperar o intervalo depois de uma recusa terminaria no primeiro
    instante, relatando de novo o erro que motivou a espera — e o intervalo
    nunca seria cumprido.
    """
    fim = enviado_em + intervalo_s
    if time.monotonic() < fim:
        print("[cnpj] Aguardando intervalo antes de nova tentativa.")
    while True:
        estado = _estado_do_perfil(page, cnpj_alvo)
        if estado == PERFIL_CORRETO:
            return DESFECHO_CONFIRMADA
        if not erro_ja_visto and _erro_representacao_visivel(page):
            return DESFECHO_ERRO_PORTAL
        if _ha_captcha(page):
            return DESFECHO_CAPTCHA
        if time.monotonic() >= fim:
            return (DESFECHO_PERFIL_OUTRO if estado == PERFIL_OUTRO
                    else DESFECHO_SEM_RESPOSTA)
        time.sleep(INTERVALO_POS_CONDICAO_S)


def _restaurar_formulario(page) -> None:
    """Fecha o que estiver aberto. Nada do estado anterior é reaproveitado."""
    try:
        page.keyboard.press("Escape")
    except Exception:  # noqa: BLE001, S110 — o formulário será reaberto do zero
        pass


def _resolver_desafio_da_representacao(page, cnpj: str, *, on_manual_challenge,
                                       fim_intervencao: float):
    """Trata o captcha da representação. Devolve True ou um DESFECHO_*.

    True significa perfil confirmado. Qualquer outro retorno é o desfecho
    observado depois da tentativa, para quem chamou decidir entre nova
    tentativa e falha.
    """
    tipo = _tipo_do_desafio(page)          # classificação UMA vez, aqui
    if tipo == TIPO_NENHUM and _ha_captcha(page):
        # CHECKBOX PRESENTE não é CHALLENGE ABERTO. `detectar_tipo_captcha` só
        # enxerga desafio aberto, então com o widget "Sou humano" ainda fechado
        # não há tipo a classificar — e o fluxo ficava girando entre "há
        # captcha" e "tipo nenhum" até esgotar as tentativas.
        #
        # `abrir_desafio` abre e NÃO resolve: a allowlist continua decidindo
        # depois, com o tipo em mãos. Chamar `solve_hcaptcha` aqui resolveria
        # qualquer tipo e passaria por cima dela.
        print("[cnpj] Widget de captcha detectado; aguardando abertura do desafio.")
        try:
            aberto = abrir_desafio(page)
        # BLE001: abrir é do resolvedor, e falhar aqui é erro técnico, não
        # trabalho para humano — mesma fronteira do `solve_hcaptcha`.
        except Exception as e:  # noqa: BLE001
            raise FalhaDoResolvedorCaptcha(
                f"nao foi possivel abrir o desafio ({type(e).__name__})."
            ) from None
        if aberto:
            tipo = _tipo_do_desafio(page)

    if tipo == TIPO_NENHUM:
        # A presença detectada não se sustentou na classificação. Já foi um
        # caminho MUDO; agora ele fala, porque é indistinguível de um timeout
        # no log e foi um dos dois suspeitos da run de 16:56.
        print("[cnpj] Presença de captcha não se confirmou na classificação.")
        return _aguardar_desfecho(page, cnpj)

    print(f"[cnpj] Desafio aberto | tipo={tipo}")
    if tipo in TIPOS_AUTOMATICOS_REPRESENTACAO:
        print(f"[cnpj] Desafio automatizável detectado | tipo={tipo}")
        try:
            # Orçamento CURTO, só aqui: a representação tem o ritmo do portal, e
            # uma resolução que se estende por um minuto chega tarde demais para
            # servir. Os demais consumidores mantêm o padrão do resolvedor.
            #
            # POR TIPO, e não um teto único: o tipo já foi classificado acima,
            # então não há motivo para a grade 3x3 — que responde numa chamada
            # sobre um screenshot parado — carregar a folga que a animação
            # precisa. Afrouxar um teto único para caber a bola encompridaria
            # também o pior caso da grade, que é o formato que roda todo dia.
            timeout_ms, deadline_s = _orcamento_do_captcha(tipo)
            # O tipo vai JUNTO. Sem isto o solver reclassificava por dentro, e
            # era a segunda decisão que escolhia o resolvedor — duas leituras
            # independentes da mesma tela, que podem discordar. Discordaram em
            # 08/09/2026: aqui deu `bola_em_movimento` (sonda 0,33%) e lá dentro
            # `grade_fused` (sonda 0,25%), com limiar em 0,3%. O desafio animado
            # foi para o resolvedor de quadro parado, respondeu certo três vezes
            # e teve as três descartadas pelo guardião de frescor — porque num
            # desafio que se mexe a impressão digital muda sempre.
            #
            # Também torna verdadeiro o que o comentário da classificação acima
            # já afirmava: "classificação UMA vez, aqui".
            automatico = solve_hcaptcha(
                page,
                gemini_timeout_ms=timeout_ms,
                deadline_s=deadline_s,
                # Fôlego extra SÓ com progresso comprovado — ver
                # DEADLINE_MAX_COM_PROGRESSO_S. Resolver a primeira rodada e ser
                # cortado na segunda desperdiça o trabalho já feito.
                deadline_max_s=DEADLINE_MAX_COM_PROGRESSO_S,
                tipo_ja_classificado=tipo)
        # BLE001: a captura ampla é o ponto. O resolvedor pode falhar de muitas
        # formas — chave ausente, dependência indisponível, página morta — e
        # todas significam o mesmo aqui: erro técnico, não trabalho para humano.
        except Exception as e:  # noqa: BLE001
            raise FalhaDoResolvedorCaptcha(
                f"o resolvedor de captcha falhou tecnicamente ({type(e).__name__})."
            ) from None
        print(f"[cnpj] Resolução automática: "
              f"{'concluída' if automatico else 'não concluída'}.")

        desfecho = _aguardar_desfecho(page, cnpj)
        if desfecho == DESFECHO_CONFIRMADA:
            return True
        if desfecho != DESFECHO_CAPTCHA:
            # Erro do portal, perfil de outro ou nada observável: quem chamou
            # decide, e há tentativa nova quando cabe.
            return desfecho
        # Ainda há captcha: o automático não bastou.
    else:
        print(f"[cnpj] Desafio requer validação manual | tipo={tipo}")

    print("[cnpj] Validação manual necessária.")
    if on_manual_challenge is None:
        raise RepresentacaoRequerIntervencao(
            "a representacao exige validacao manual e nao ha como solicita-la.")

    while True:
        restantes = fim_intervencao - time.monotonic()
        if restantes <= 0:
            raise RepresentacaoExpirada(
                "a validacao manual nao foi concluida no prazo.")

        resposta = on_manual_challenge(segundos_restantes=restantes)
        if resposta == CANCELAR:
            raise RepresentacaoCancelada("a validacao manual foi cancelada.")
        if resposta == EXPIRADO:
            raise RepresentacaoExpirada(
                "a validacao manual nao foi concluida no prazo.")

        # CONTINUAR NÃO É CONFIRMAÇÃO. Quem confirma é o portal.
        print("[cnpj] Aguardando desfecho da representação...")
        desfecho = _aguardar_desfecho(page, cnpj)
        if desfecho == DESFECHO_CONFIRMADA:
            return True
        if desfecho != DESFECHO_CAPTCHA:
            return desfecho


# Recuo progressivo diante do "acesso automatizado", na representacao.
#
# -------------------------------------------------------------------------
# DE ONDE VEM ESTA LISTA, E POR QUE ELA NAO FOI ESCOLHIDA AQUI
#
# E a do `perfil.py` do rpa-consulta-contencioso, copiada de proposito. O
# comentario de lá e a medicao que eu nao tinha:
#
#     O portal não diz "não", diz "tente novamente mais tarde" — é
#     bloqueio transitório, e esperar é a resposta que ele próprio pede.
#     O que faltava era escala: cinco tentativas de 5 a 10 segundos
#     somavam ~35 s, e "mais tarde" não é meio minuto.
#
# Comeca em 15 s e nao em 5 porque tentativa curta demais gasta uma das
# poucas que existem e ainda reclica dentro da janela em que o portal
# acabou de recusar.
#
# -------------------------------------------------------------------------
# E POR QUE ISTO CONTRADIZ O COMENTARIO QUE EU ESCREVI ABAIXO
#
# Ali eu escrevi «insistir aqui e o pior movimento possivel: cada nova ida
# reforca o sinal que causou o bloqueio». Era palpite, nao medicao. A
# automacao irma bate no MESMO bloqueio, com a MESMA frase do portal, e
# sobrevive esperando — roda 76 empresas por dia na mesma conta.
#
# O que a medicao do Save Guias acrescenta, em 09/12/2026: das 17 runs
# bloqueadas do dia, TODAS processaram zero empresas. O bloqueio pega a
# PRIMEIRA representacao, quando a run ja pagou o login, o dialogo do
# certificado e o dispositivo. Run bloqueada vive 163 s em media; run que
# completa, 268 s. A espera de ~4 min custa menos que o login jogado fora,
# e nao custa login nenhum: a sessao ja esta de pe.
#
# -------------------------------------------------------------------------
# VAZIO POR PADRAO, E ISSO E DELIBERADO
#
# Esta biblioteca e compartilhada com o Save Process, que nao pediu
# mudanca de comportamento. Sem a lista, o caminho e byte por byte o de
# antes: levanta `BloqueioPorAutomacao` na hora.
ESPERAS_BLOQUEIO_MS_SUGERIDAS = (15_000, 30_000, 60_000, 120_000)


def _representar_cnpj_procurador(page, cnpj: str, *,
                                 on_manual_challenge=None,
                                 prazo_intervencao_s: float = 300.0,
                                 esperas_bloqueio_ms=(),
                                 log=None) -> bool:
    """Representa o CNPJ, absorvendo o bloqueio transitorio por automacao.

    Envolve `_representar_uma_rodada`, que e a funcao de sempre e nao
    mudou: uma rodada inteira de representacao, com o laco de tentativas
    e a ordem de verificacao dos desfechos que foram comprados com run.

    Envolver em vez de mexer no laco e a escolha. O laco de lá distingue
    recusa de procuracao, captcha, perfil trocado para outro e janela
    muda, e cada ramo tem um comentario com a run que o pagou. Enfiar um
    quinto contador no meio dele seria mexer onde eu nao sei o suficiente.
    O bloqueio e de outra natureza: ele nao e um desfecho da tentativa, e
    a tentativa INTEIRA nao valendo — entao a repeticao mora fora.

    `log` existe por um motivo operacional: esta biblioteca fala por
    `print`, que nao chega ao log da plataforma. O runner tem um vigia que
    mata run silenciosa, e uma espera de 120 s muda seria lida como run
    perdida. Cada espera se anuncia.
    """
    esperas = tuple(esperas_bloqueio_ms or ())
    falar = log if callable(log) else (lambda msg, **kw: print(
        "[cnpj] " + msg + ("" if not kw else " " + repr(kw))))

    # `None` no fim e a rodada SEM rede: se ela bloquear, propaga.
    #
    # Assim o numero de rodadas e len(esperas) + 1, e nao len(esperas) —
    # a ultima espera tem de ser seguida de uma tentativa, senao esperar
    # 120 s para nao tentar nada e so atrasar o fracasso.
    for espera_ms in (*esperas, None):
        try:
            return _representar_uma_rodada(
                page, cnpj,
                on_manual_challenge=on_manual_challenge,
                prazo_intervencao_s=prazo_intervencao_s)
        except BloqueioPorAutomacao:
            if espera_ms is None:
                raise
            falar("Acesso automatizado na representacao — aguardando",
                  espera_ms=espera_ms,
                  de_um_total_de=len(esperas))
            try:
                page.wait_for_timeout(espera_ms)
            except Exception:
                # Pagina morta no meio da espera: nao ha o que retentar,
                # e mascarar isso como bloqueio esconderia a causa.
                raise
            # O formulario fica no estado em que o portal o deixou — com
            # o popup aberto e a mensagem de erro ainda na tela. Sem
            # restaurar, a rodada seguinte LE A MENSAGEM ANTIGA e conclui
            # bloqueio sem ter tentado nada. O contencioso pagou por esse
            # mesmo detalhe com um ciclo inteiro.
            try:
                _restaurar_formulario(page)
            except Exception:  # noqa: BLE001, S110
                pass
    # Inalcancavel: a tupla sempre termina em `None`, que propaga.
    raise AssertionError("laco de recuo do bloqueio saiu sem desfecho")


def _representar_uma_rodada(page, cnpj: str, *,
                            on_manual_challenge=None,
                            prazo_intervencao_s: float = 300.0) -> bool:
    """Representa o CNPJ como Procurador e CONFIRMA que o perfil trocou.

    UMA tentativa é a OPERAÇÃO inteira: abrir o formulário, preencher, escolher
    Procurador, enviar, observar o desfecho, resolver captcha se houver, e
    observar de novo.

    Dois desfechos pedem nova tentativa, por motivos diferentes:

      * `.mensagemErro` visível — o portal recusou, e disse isso;
      * nada observável na janela — o portal não respondeu nada que se possa
        interpretar. Isso NÃO é prova de recusa, e por isso o log não diz que
        houve uma; mas também não é prova de falha definitiva, e tratá-lo como
        terminal deixou uma run morrer na primeira tentativa.

    Nos dois casos espera-se o intervalo mínimo DESDE O ENVIO antes de repetir —
    a solicitação anterior pode ainda estar em processamento.

    Perfil de OUTRO documento ativo encerra na hora: repetir não conserta.

    `on_manual_challenge` é opcional e BLOQUEANTE: chamado apenas quando há
    captcha na representação **e a resolução automática não bastou**, deve
    devolver `CONTINUAR`, `CANCELAR` ou `EXPIRADO`. Recebe `segundos_restantes`
    do prazo TOTAL. A biblioteca não conhece a interface que o implementa.

    `prazo_intervencao_s` é um deadline MONOTÔNICO total: reabrir a intervenção
    não reinicia a contagem, senão uma sequência de tentativas esticaria a
    espera indefinidamente.

    Devolve True só com a pós-condição confirmada. Nunca devolve True por
    clique realizado. Levanta uma das exceções tipadas acima quando não confirma.
    """
    cnpj = _normalizar_cnpj(cnpj)
    fim_intervencao = time.monotonic() + prazo_intervencao_s
    recusas = 0

    for tentativa in range(1, MAX_TENTATIVAS_REPRESENTACAO + 1):
        if tentativa > 1:
            print(f"[cnpj] Tentativa {tentativa}/{MAX_TENTATIVAS_REPRESENTACAO} "
                  "da representação.")
        try:
            _preencher_formulario_representacao(page, cnpj)
        except Exception as e:
            print(f"[cnpj] Erro ao enviar o formulário: {type(e).__name__}")
            if tentativa == MAX_TENTATIVAS_REPRESENTACAO:
                raise RepresentacaoNaoConfirmada(
                    "nao foi possivel enviar o formulario de representacao.") from None
            _restaurar_formulario(page)
            time.sleep(1)
            continue

        enviado_em = time.monotonic()
        print("[cnpj] Aguardando desfecho da representação...")
        desfecho = _aguardar_desfecho(page, cnpj)

        # ── Governo dos desfechos DESTA tentativa ────────────────────────────
        #
        # Enquanto não houve nova submissão, tudo o que se observa pertence à
        # tentativa em curso. Antes o desfecho descoberto durante o intervalo
        # era observado e depois DESCARTADO: só `confirmada` e `perfil_outro`
        # tinham efeito, e uma recusa ou um captcha tardios sumiam.
        #
        # Este laço é o ÚNICO lugar onde um `DESFECHO_*` tem semântica. Sair
        # dele significa que a tentativa acabou e uma nova pode começar.
        recusou = False
        anunciados = set()
        tratamentos = 0

        while True:
            if desfecho not in anunciados:
                print(f"[cnpj] Desfecho observado | tipo={desfecho}")
                anunciados.add(desfecho)

            if desfecho == DESFECHO_CONFIRMADA:
                print("[cnpj] Perfil representado confirmado.")
                return True

            if desfecho == DESFECHO_PERFIL_OUTRO:
                # Observação EXPLÍCITA de representação errada. Repetir às
                # cegas três vezes não a transforma na certa.
                #
                # MAS não depois de uma recusa. Quando o portal recusa, o
                # perfil ativo continua sendo o antigo POR DEFINIÇÃO — a troca
                # não aconteceu porque ele não deixou. Isso não é
                # "representação errada": é a consequência esperada da recusa,
                # e tratá-la como sessão quebrada custa caro.
                #
                # Medido em 11/09/2026 sobre 12 runs e 51 empresas: acontece em
                # 10% delas. RUN-183302e5, COMÉRCIO E INDÚSTRIA:
                #
                #     19:01:17  Representação solicitada
                #     19:01:35  Portal recusou      → recusas = 1 (limite 2)
                #     19:01:52  PERFIL_OUTRO        → RepresentacaoNaoConfirmada
                #               → ErroPerfil → login novo: 106,6s e um captcha
                #               → e o portal recusou mais duas vezes
                #
                # O `recusas` estava em 1 com limite 2: o código PRETENDIA
                # tentar de novo, barato, na mesma sessão. Este ramo roubava
                # essa intenção e trocava por um login inteiro.
                #
                # O caro não são os 106 segundos — é o dispositivo a mais no
                # gov.br. `dispositivos_maximo` derrubou duas runs hoje, e ele
                # mata o lote inteiro, não uma empresa.
                #
                # A proteção original continua de pé: consultar com o perfil
                # errado é impedido por `confirmar_perfil`, que o runner roda
                # antes de ler qualquer processo — barreira independente desta.
                if not recusou:
                    raise RepresentacaoNaoConfirmada(
                        "o perfil ativo nao e o solicitado.")
                # Conta e SAI do laço interno.
                #
                # Converter para `ERRO_PORTAL` e seguir no `while` era laço
                # infinito: `recusou` já é True, então o contador não sobe, o
                # limite nunca é atingido, e `_observar_intervalo` devolve
                # `PERFIL_OUTRO` de novo — para sempre. Peguei isso porque o
                # teste que exercita o laço travou a suíte.
                #
                # Contar é o certo: este é um desfecho NOVO, observado depois
                # do intervalo cumprido, e não a mesma recusa relida. Sair do
                # `while` devolve a vez ao `for tentativa`, que reenvia o
                # formulário — a segunda tentativa que o limite já previa.
                # SAI do laço interno, SEM contar de novo.
                #
                # A recusa e este `PERFIL_OUTRO` são o MESMO evento: o portal
                # disse não, e por isso o perfil não trocou. `recusou` existe
                # exatamente para não contar duas vezes a mesma recusa dentro
                # de uma tentativa — incrementar aqui atingia o limite na
                # primeira ida e eliminava a segunda tentativa, que é tudo o
                # que esta correção queria preservar.
                #
                # Converter para `ERRO_PORTAL` e continuar no `while` era pior:
                # laço infinito, porque com `recusou` já True o contador nunca
                # sobe e o limite nunca chega. Os dois erros foram pegos pelo
                # teste que exercita o laço de verdade.
                #
                # Sair devolve a vez ao `for tentativa`, que reenvia o
                # formulário. Lá `recusou` volta a False, então a recusa da
                # segunda ida conta — e aí sim o limite é atingido.
                print("[cnpj] Perfil segue o antigo porque o portal recusou — "
                      "é a recusa, não sessão quebrada. Sem login novo.")
                break

            if desfecho == DESFECHO_CAPTCHA:
                if tratamentos >= MAX_TRATAMENTOS_CAPTCHA:
                    # Evidência EXPLÍCITA: há captcha ativo e o fluxo não
                    # conseguiu avançá-lo. Isso não é "sem resposta", e não
                    # autoriza clicar Representar de novo — enviar por cima de
                    # um captcha que pertence a esta tentativa seria submeter
                    # às cegas. Nem cabe esperar o intervalo: ele existe ANTES
                    # de uma nova submissão, e não haverá nenhuma.
                    print(f"[cnpj] Captcha continua ativo após {tratamentos} "
                          "tratamento(s) — encerrando por falha técnica.")
                    raise FalhaDoResolvedorCaptcha(
                        "o captcha da representacao nao pode ser tratado.")
                tratamentos += 1
                resultado = _resolver_desafio_da_representacao(
                    page, cnpj, on_manual_challenge=on_manual_challenge,
                    fim_intervencao=fim_intervencao)
                desfecho = (DESFECHO_CONFIRMADA if resultado is True
                            else resultado)
                continue

            # Bloqueio da SESSAO nao gasta tentativa: nao ha o que retentar.
            #
            # Cai fora na hora, sem o intervalo de 31s e sem consumir recusa.
            # Insistir aqui e o pior movimento possivel: cada nova ida reforca
            # o sinal que causou o bloqueio, e o custo e um login e um captcha
            # por empresa para ouvir a mesma frase.
            if desfecho == DESFECHO_BLOQUEIO_AUTOMACAO:
                print("[cnpj] Portal bloqueou o acesso por considerar a sessao "
                      "automatizada. Nao e recusa de procuracao — encerrando.")
                raise BloqueioPorAutomacao(
                    "o portal bloqueou o acesso por caracterizar a sessao como "
                    "automatizada. A procuracao NAO foi recusada; a sessao foi. "
                    "Nenhuma empresa restante foi consultada.")

            if desfecho == DESFECHO_ERRO_PORTAL:
                if not recusou:
                    recusas += 1
                    recusou = True
                if recusas >= RECUSAS_PARA_DESISTIR:
                    print(f"[cnpj] Portal recusou {recusas} vezes — a resposta "
                          "é a resposta. Não há terceira tentativa.")
                    break
                print("[cnpj] Portal recusou a tentativa; aguardando intervalo "
                      "antes de repetir.")
            else:
                print("[cnpj] Nenhum desfecho observável dentro da janela.")
                print("[cnpj] Representação sem desfecho observável; aguardando "
                      "intervalo antes de repetir.")

            if tentativa == MAX_TENTATIVAS_REPRESENTACAO:
                break

            # Completa o intervalo que faltar — imediato se já passou — sem
            # deixar de observar. O que aparecer aqui volta a ser governado
            # pelo mesmo laço, e não descartado.
            proximo = _observar_intervalo(page, cnpj, enviado_em,
                                          erro_ja_visto=recusou)
            if proximo == DESFECHO_SEM_RESPOSTA:
                break                  # intervalo cumprido e nada novo
            desfecho = proximo

        # As DUAS saídas: o teto de tentativas e o teto de recusas.
        #
        # O `break` lá dentro sai só do `while` — o `for` continuava para a
        # tentativa seguinte, `recusou` era reposto a False, e a recusa nova
        # contava de novo. Medido na RUN-039e0604: três empresas com "o portal
        # recusou a representacao 3 vez(es)", com o limite valendo 2.
        #
        # A mensagem já era a nova, o que provava que o código estava no ar e
        # mesmo assim gastava a terceira tentativa. Guarda que existe e não
        # interrompe é pior que guarda nenhuma: dá a impressão de estar
        # protegendo.
        if tentativa == MAX_TENTATIVAS_REPRESENTACAO or recusas >= RECUSAS_PARA_DESISTIR:
            break
        _restaurar_formulario(page)

    if recusas >= RECUSAS_PARA_DESISTIR:
        raise RepresentacaoRejeitadaPeloPortal(
            f"o portal recusou a representacao {recusas} vez(es).")
    raise RepresentacaoNaoConfirmada(
        "o portal nao confirmou a representacao do perfil.")


# ---------------------------------------------------------------------------
# Função principal
# ---------------------------------------------------------------------------

# AO_DESCARTAR_SESSAO — o gancho de saida, e por que ele e um gancho
#
# Falha depois do login deixa a sessao gov.br de pe. O `_abortar` fecha a
# janela, e fechar a janela nao e sair: o dispositivo segue contado na conta
# ate expirar, e a divida volta horas depois, em outra run, como
# `dispositivos_maximo`.
#
# POR QUE NAO O LOGOUT AQUI DENTRO: a trilha de saida nao mora nesta
# biblioteca. Ela esta mapeada no runner, comprada com run — o
# `#sairSeguranca` do e-CAC por IDENTIFICADOR, a janela maximizada antes de
# procurar o menu, a aba nova quando a atual morreu em `chrome-error://`.
# Copiar isso para ca criaria duas versoes que divergem na primeira
# correcao. Entao a biblioteca diz QUANDO sair e quem chama diz COMO.
#
# O CASO QUE TROUXE ISTO, 09/12/2026: `BloqueioPorAutomacao` esta FORA de
# `DESFECHOS_COM_SESSAO_VIVA`, de proposito — reaproveitar a sessao e
# insistir no que causou o bloqueio. So que «nao reaproveitar» e «nao
# encerrar» sao decisoes diferentes, e ate hoje havia um canal so para as
# duas: a sessao nao vinha anexada, e o runner so conseguia AVISAR do
# vazamento que nao podia estancar.
#
# Sem o gancho passado, o comportamento e identico ao de antes.
#
# Falha no gancho nao esconde a falha original nem impede o `_abortar` —
# sem ele, a tentativa seguinte morre com «Sync API inside the asyncio
# loop», medido em 02/12/2026.


def main(
    cert_name: str | None = None,
    cert_pfx_path: str | None = None,
    cert_pfx_passphrase: str | None = None,
    project_dir: "Path | str | None" = None,
    cnpj: str | None = None,
    cert_subject_cn: str | None = None,
    cert_serial: str = "",
    policy_ok: bool | None = None,
    on_manual_challenge=None,
    prazo_intervencao_s: float = 300.0,
    ao_descartar_sessao=None,
    esperas_bloqueio_ms=(),
    log=None,
):
    """Realiza o login nos Serviços da Receita Federal e retorna (playwright, context, page).

    Há duas formas de informar o certificado:

    A) Certificado do Windows Certificate Store (recomendado, igual ao eCAC) —
       passe `cert_subject_cn` (CN do cert escolhido pelo usuário num dropdown que
       lista os certs instalados na máquina). O Chrome apresenta o cert via CAPI e
       a flag --auto-select-certificate-for-urls escolhe o correto pelo CN, sem
       diálogo. Não usa arquivo .pfx nem senha. Requer que a policy de auto-seleção
       esteja ativa (ver cert_windows.iniciar_guarda no projeto chamador); se não
       estiver (`policy_ok=False`), um fallback via pywinauto seleciona o cert pelo
       serial na janela nativa do Chrome.

    B) Arquivo .pfx (legado) — via `cert_name`, `cert_pfx_path`+`cert_pfx_passphrase`
       ou as variáveis do .env. Passa o certificado ao Patchright como
       client_certificates. Pode falhar com certs ICP-Brasil (SSL alert 40).

    Args:
        cert_name:
            Nome (ou parte do nome) do certificado em C:\\Certificados (modo B).
            A senha é lida automaticamente do senhas.json.

        cert_pfx_path:
            Caminho absoluto para o arquivo .pfx (modo B). Requer cert_pfx_passphrase.

        cert_pfx_passphrase:
            Senha do .pfx informado em cert_pfx_path (modo B).

        project_dir:
            Diretório do projeto chamador. Usado para localizar o .env e
            salvar o perfil do Chrome. Padrão: Path.cwd().

        cnpj:
            CNPJ da empresa a representar como Procurador após o login.
            Aceita com ou sem formatação. Se None, retorna sem representar.

        cert_subject_cn:
            CN do certificado escolhido no Windows Certificate Store (modo A).
            Quando informado, tem prioridade sobre o modo B.

        cert_serial:
            Serial do cert escolhido (modo A) — usado pelo fallback pywinauto para
            casar a linha certa na janela nativa quando há CNs iguais.

        policy_ok:
            True se a policy de auto-seleção do registro está ativa (Chrome escolhe
            sozinho). False ativa o fallback pywinauto na janela de certificado.

    Returns:
        Tupla (p, context, page) em caso de sucesso, ou None em caso de falha.

    Exemplos:
        # Modo A — cert do Windows Store (CN escolhido no formulário):
        resultado = fazer_login(cert_subject_cn="<EMPRESA>:<CNPJ>", cnpj="<CNPJ>")

        # Modo B — legado, via .pfx:
        resultado = fazer_login(cert_name="<nome do certificado>", cnpj="<CNPJ>")
    """
    if project_dir is None:
        project_dir = Path.cwd()
    project_dir = Path(project_dir)

    # `None` (o padrão) significa DESCUBRA, não "assuma que sim". Quem chama
    # pode continuar forçando o valor; ninguém mais é obrigado a saber como a
    # máquina está configurada para que o login funcione nela.
    if policy_ok is None:
        policy_ok = politica_de_certificado_instalada()
        print(f"[cert] Política AutoSelectCertificateForUrls: "
              f"{'encontrada' if policy_ok else 'AUSENTE — o diálogo será fechado pelo fallback'}.")

    # --- Modo A: certificado do Windows Certificate Store (via CN) ---
    #
    # O CN também vem do AMBIENTE quando o parâmetro não foi passado.
    #
    # Quem instala o certificado já publica `CERT_SUBJECT_CN` no ambiente antes
    # de chamar o login — mas esta função lia só o parâmetro. Resultado: o CN
    # existia, ninguém lia, `usar_windows_store` ficava False e caíam TRÊS
    # coisas de uma vez: a flag de auto-seleção não era montada, o fallback que
    # fecha o diálogo não era armado, e o login caía no modo .pfx, que este
    # próprio arquivo documenta como quebrado com ICP-Brasil (o proxy TLS do
    # Node responde SSL alert 40).
    #
    # O diálogo "Selecione um certificado" ficava aberto esperando uma pessoa.
    if not (cert_subject_cn and cert_subject_cn.strip()):
        do_ambiente = os.getenv("CERT_SUBJECT_CN", "").strip()
        if do_ambiente:
            cert_subject_cn = do_ambiente
            print("[cert] CN lido do ambiente (CERT_SUBJECT_CN).")
    usar_windows_store = bool(cert_subject_cn and cert_subject_cn.strip())
    resolved_path = resolved_pass = None

    if usar_windows_store:
        os.environ["CERT_SUBJECT_CN"] = cert_subject_cn.strip()
    else:
        # --- Modo B (legado): resolver .pfx ---
        resolved_path, resolved_pass = _resolver_certificado(
            cert_pfx_path, cert_pfx_passphrase, cert_name, project_dir
        )

    user_data_dir = str(project_dir / "chrome_debug_profile")
    os.makedirs(user_data_dir, exist_ok=True)
    _configurar_download(user_data_dir)

    # --- Montar argumentos de lançamento do Chrome ---
    # `--remote-debugging-port=9222` SAIU daqui em 10/09/2026.
    #
    # Ninguem se conectava nela: era a unica referencia a 9222 nos tres repos.
    # Em troca custava duas coisas. Marcador de automacao — porta de depuracao
    # aberta e um dos sinais que fingerprinting procura. E buraco de seguranca:
    # qualquer processo local podia se conectar e dirigir um navegador
    # autenticado no e-CAC, com certificado carregado.
    #
    # `--disable-blink-features=AutomationControlled` SAIU EM 09/12/2026.
    #
    # Ela entrou em 10/09 pelo motivo certo — sem ela `navigator.webdriver`
    # responde `true` e a pagina descobre a automacao em uma linha de
    # JavaScript. So que quem ja resolve isso e o PATCHRIGHT, que e o driver
    # que esta linha de cima importa, e ele resolve por DENTRO: remove o sinal
    # do proprio binario, sem flag.
    #
    # A documentacao do patchright pede para NAO passar esta flag. Passa-la
    # por fora desfaz o trabalho dele de duas formas:
    #
    #   1. muda o comportamento do Chrome de um jeito que Chrome de gente nao
    #      tem, e isso e fingerprint;
    #   2. faz o Chrome mostrar a tarja «voce esta usando sinalizadores de
    #      linha de comando nao suportados», que aparece em TODA captura de
    #      tela das sessoes bloqueadas.
    #
    # A COMPARACAO QUE DECIDIU, medida em 09/12 entre duas automacoes que
    # rodam na MESMA maquina, com a MESMA conta gov.br e por esta MESMA
    # biblioteca:
    #
    #     contencioso   0.1.14   sem a flag, com --remote-debugging-port   NAO bloqueado
    #     Save Guias    0.1.116  com a flag, sem a porta                   28% de bloqueio
    #
    # O contencioso ainda abre a porta de depuracao 9222, que esta versao
    # removeu por ser sinal de automacao — e e ele que passa. As mudancas de
    # disfarce sao a unica diferenca entre os dois, e estao do lado que e
    # barrado.
    #
    # Duas camadas de disfarce brigando e pior que uma so. Fica o patchright,
    # que e a que foi feita para isto.
    chrome_args = [
        "--start-maximized",
    ]
    if usar_windows_store:
        chrome_args.append(_build_auto_select_cert_flag(cert_subject_cn))

    launch_kwargs = dict(
        user_data_dir=user_data_dir,
        channel="chrome",
        headless=False,
        no_viewport=True,
        ignore_https_errors=True,
        accept_downloads=True,
        args=chrome_args,
        # `ignore_default_args=["--enable-automation"]` SAIU JUNTO, pelo mesmo
        # motivo: era a outra metade do disfarce manual. Remover um default do
        # driver tambem e um desvio do Chrome comum, e o patchright ja decide
        # sozinho o que mandar. A automacao que nao e bloqueada nao mexe nisto.
        # Sem isto o patchright acrescenta `--no-sandbox` sozinho:
        #
        #     if (options2.chromiumSandbox !== true)
        #       chromeArguments.push("--no-sandbox");
        #
        # E o Chrome exibe a tarja amarela "Você está usando uma sinalização
        # de linha de comando não suportada: --no-sandbox". Quem normalmente
        # SUPRIME essa tarja é `--enable-automation` — que a linha acima tira,
        # de proposito, para matar a outra tarja. Uma correcao de deteccao
        # destapou um aviso que anuncia automacao em letras garrafais.
        #
        # Visto em print da tela em 10/09/2026, com a tarja no topo do e-CAC.
        # Ela ainda empurra a pagina uns 40px para baixo, o que desloca tudo
        # que se mede por coordenada.
        #
        # Aqui e Windows com Chrome real: nao ha motivo para desligar o
        # sandbox. Ligado, a flag nao e passada e a tarja nao existe.
        chromium_sandbox=True,
        # Nenhuma permissao concedida, e — o que importa — nenhum BALAO.
        #
        # Declarar a lista (ainda que vazia) faz o Playwright responder aos
        # pedidos de permissao pelo protocolo, em vez de deixar o Chrome
        # desenhar a bolha nativa. Sem isto, perfil novo + `headless=False`
        # produz o balao de verdade na tela.
        #
        # Capturado em print pelo Jean em 10/09/2026:
        #
        #     sso.acesso.gov.br quer / Saber sua localizacao
        #     [Permitir ao acessar o site] [Permitir desta vez] [Nunca permitir]
        #
        # Bolha nativa nao e elemento da pagina: nenhum seletor a fecha, e ela
        # fica por cima. E a mesma familia do modal de cookies e do tutorial —
        # UI atravessando a automacao —, so que esta nem e do site.
        #
        # Vazia, e nao `["geolocation"]`: conceder entregaria a localizacao
        # real da VM sem necessidade. O que se quer e que o pedido seja
        # RESPONDIDO, nao atendido.
        permissions=[],
    )
    if not usar_windows_store and resolved_path and resolved_pass:
        launch_kwargs["client_certificates"] = _build_client_certificates(
            resolved_path, resolved_pass
        )
    elif not usar_windows_store:
        print("[cert] Nenhum certificado configurado. O navegador abrirá sem certificado embutido.")

    # --- Iniciar Playwright e Chrome ---
    # Qualquer falha daqui em diante precisa encerrar o Playwright (ver _abortar):
    # deixar a instância viva mantém o event loop rodando na thread e quebra a
    # próxima tentativa com "Sync API inside the asyncio loop".
    # Antes de subir o driver: ver `_driver_sobrevive_a_rejeicao_nao_tratada`.
    _driver_sobrevive_a_rejeicao_nao_tratada()
    p = sync_playwright().start()
    try:
        context = p.chromium.launch_persistent_context(**launch_kwargs)

        page = context.pages[0] if context.pages else context.new_page()
        print("Chrome aberto.")
    except Exception:
        _abortar(p, None)
        raise

    # O login ja passou? E a pergunta que separa «nao ha o que fechar» de
    # «ha uma sessao gov.br de pe que vai vazar se eu so fechar a janela».
    #
    # Ate 09/12/2026 o `except Exception` abaixo chamava `_abortar` nos dois
    # casos. No segundo isso e fechar a janela e ir embora: o dispositivo fica
    # contado na conta ate expirar por inatividade, e a divida volta horas
    # depois, em OUTRA run, como `dispositivos_maximo`.
    logado = False

    try:
        # --- Verificar sessão já ativa ---
        if _ja_logado(page):
            print("  -> Sessão ativa detectada. Pulando etapas de autenticação.")

        # --- 1ª navegação para a URL de login ---
        try:
            page.goto(SERVICOS_RF_URL, wait_until="domcontentloaded", timeout=30_000)
            print("  -> página inicial carregada.")
        except Exception as e:
            # O TIPO NÃO DIZ NADA, E A MENSAGEM DIZ TUDO — 12/11/2026.
            #
            # Este bloco imprimia só `type(e).__name__`, e o Playwright
            # chama QUALQUER falha de navegação de `Error`. Medido no
            # projeto de emissão de guias em 12/11/2026: seis runs
            # perdidas (RUN-e2c4c547, RUN-79e69994, RUN-b60e7d18,
            # RUN-7c1a4e79, RUN-c1fe5d91) tendo como única pista a
            # palavra "Error", enquanto `curl` respondia 200 em 0,2s da
            # mesma máquina. O motivo real mora no `net::ERR_...` da
            # mensagem, e ele estava sendo jogado fora.
            #
            # Só a primeira linha: o `Call log` do Playwright vem junto
            # e não cabe no resumo de um passo.
            _msg = str(e).strip()
            motivo = _msg.splitlines()[0][:300] if _msg else type(e).__name__
            print(f"  -> erro no goto: {type(e).__name__}: {motivo}")
            registrar_erro(
                f"Login: erro ao abrir a página de login. "
                f"{type(e).__name__}: {motivo}")
            return _abortar(p, context)

        # Fecha popups que aparecem ao abrir o portal (cookies + tour de boas-vindas)
        _fechar_popups_iniciais(page)

        # A tela ABRIU, mas abriu o quê? Página de erro não tem botão nenhum.
        #
        # Este projeto já fez este mesmo argumento para o botão do
        # CERTIFICADO, e a proteção ficou só lá: "a automação caça 'Seu
        # certificado digital' dentro de uma tela de 408/404, onde ele
        # legitimamente não existe, e reporta 'botão não encontrado' —
        # mandando quem lê investigar o seletor, que é o lugar errado".
        #
        # Vale igual aqui, e hoje custou caro. Medido em 11/09/2026,
        # RUN-7e9b0015, com perfil novo `sessao-3b166773531c`:
        #
        #     -> página inicial carregada.
        #     Clicando em 'Entrar com gov.br'...
        #     -> botão 'Entrar com gov.br' não encontrado em nenhum seletor.
        #     Login concluído em 15.4s
        #
        # Quinze segundos — o teto do primeiro seletor — gastos varrendo uma
        # tela que não tinha o botão. E o portal produziu TRÊS variantes de
        # 404 só em 10/09: a crua sem título, a estilizada com título da
        # marca, e o `?logoutCertificadoDigital&codErro`. `inspecionar_corpo`
        # cobre as três.
        #
        # Recarregar uma vez antes de desistir: as três variantes que vimos
        # foram transitórias — o Jean deu refresh à mão numa delas e o portal
        # voltou ao normal.
        erro_inicial = pagina_de_erro_http(page, inspecionar_corpo=True)
        if erro_inicial:
            print(f"  -> portal respondeu HTTP {erro_inicial} na primeira "
                  "tela. Recarregando antes de procurar o botão.")
            try:
                page.goto(SERVICOS_RF_URL, wait_until="domcontentloaded",
                          timeout=30_000)
                page.wait_for_timeout(1_500)
                _fechar_popups_iniciais(page)
            except Exception:  # noqa: BLE001
                pass
            erro_inicial = pagina_de_erro_http(page, inspecionar_corpo=True)
            if erro_inicial:
                registrar_erro(
                    f"Login: portal respondeu HTTP {erro_inicial} na primeira "
                    "tela, e o recarregamento não resolveu.")
                return _abortar(p, context)

        # ANTES de gastar captcha: a tarja de limite de dispositivos aparece
        # ja na primeira tela, e nenhuma tentativa passa enquanto ela estiver
        # ali. Seguir daqui custaria um desafio de captcha e o orcamento do
        # login inteiro para terminar no mesmo lugar.
        if _limite_de_dispositivos(page):
            print("  -> gov.br: limite de dispositivos conectados. Encerrando "
                  "sem tentar autenticar.")
            _abortar(p, context, pausar=True, page=page)
            raise LimiteDeDispositivosGovBr(
                "gov.br recusou: número máximo de dispositivos conectados "
                "simultaneamente com esta conta. Desconecte um dispositivo em "
                "acesso.gov.br (Meus dispositivos conectados) ou aguarde as "
                "sessões antigas expirarem.")

        # Já logado é DESFECHO, não observação.
        #
        # Este `if` só imprimia. A execução seguia para `_clicar_entrar_govbr`
        # e procurava um botão que, estando logado, legitimamente não existe —
        # e a ausência dele era declarada falha de login.
        #
        # Medido em 10/09/2026, RUN-1aa3607c, duas empresas seguidas:
        #
        #     -> Redirecionado automaticamente. Login concluído.
        #     Clicando em 'Entrar com gov.br'...
        #     -> botão 'Entrar com gov.br' não encontrado em nenhum seletor.
        #     ERRO: Login: botão não encontrado em nenhum dos seletores.
        #
        # Três linhas de log em que a primeira já respondia a pergunta.
        #
        # Vira alcançável quando a sessão anterior NÃO morreu — e ela não
        # morre: o logout do Serviços RF ainda não está mapeado, e o log diz
        # isso em bom português ("seguirá ocupando um dispositivo no gov.br
        # até expirar"). Perfil com sessão viva entra sozinho. Ou seja, quanto
        # PIOR o encerramento, mais empresas caem aqui.
        #
        # O laço do certificado, logo abaixo, sempre teve a guarda certa
        # (`if _ja_logado(page): break`). Aqui ela faltava.
        ja_entrou = _ja_logado(page)
        if ja_entrou:
            print("  -> Redirecionado automaticamente. Login concluído.")

        # --- Clicar em "Entrar com gov.br" ---
        if not ja_entrou and not _clicar_entrar_govbr(page):
            # Recarregar uma vez antes de desistir, como a página de erro acima.
            #
            # RUN-35b011a7 (14/09/2026), YAGO DAMASCENO, primeira empresa do
            # lote, perfil novo:
            #
            #     20:35:13  -> página inicial carregada.
            #     20:35:24  Clicando em 'Entrar com gov.br'...
            #     20:35:47  -> botão 'Entrar com gov.br' não encontrado.
            #
            # Sem página de erro e sem tarja: a home simplesmente não trouxe o
            # botão. A empresa foi dada como "ErroPerfil" em 40 s, e a seguinte
            # do mesmo lote, com login novo, passou. `_refazer_entrada_govbr`
            # reabre o portal, fecha os popups, aceita a sessão que voltou
            # sozinha e clica de novo.
            print("  -> recarregando o portal e procurando o botão mais uma vez.")
            if not _refazer_entrada_govbr(page):
                registrar_erro("Login: botão 'Entrar com gov.br' não encontrado "
                               "em nenhum dos seletores, nem depois de recarregar.")
                try:
                    shot = str(project_dir / "_debug_govbr_btn.png")
                    page.screenshot(path=shot, full_page=True)
                    print("     screenshot de debug gravado.")
                except Exception:  # noqa: BLE001, S110 — debug nunca derruba
                    pass
                return _abortar(p, context)

        try:
            page.wait_for_load_state("domcontentloaded", timeout=20_000)
        except Exception:
            pass
        print("  -> navegação após 'Entrar com gov.br' concluída.")

        # A tela saiu MESMO da home? Captcha aberto na home é resolvido aqui.
        # Ver `_aguardar_saida_da_home`.
        if not ja_entrou:
            saida = _aguardar_saida_da_home(page, "captcha-pos-govbr")
            if saida == "captcha_falhou":
                registrar_erro("Login: captcha aberto na home do portal não foi "
                               "resolvido após 'Entrar com gov.br'.")
                return _abortar(p, context)

        if _ja_logado(page):
            print("  -> Redirecionado automaticamente após gov.br. Login concluído.")

        # --- Resolver captcha após "Entrar com gov.br" (se aparecer) ---
        if not _try_solve_captcha(page, "captcha-pos-govbr"):
            if _ja_logado(page):
                print("  -> Captcha falhou mas já está logado. Continuando.")
            else:
                registrar_erro("Login: captcha não resolvido após 'Entrar com gov.br'.")
                print("[captcha] 3 tentativas falharam. Abortando.")
                return _abortar(p, context)

        # Verifica bloqueio logo após resolver captcha do govbr
        if not _ja_logado(page) and _acesso_bloqueado(page):
            if not _recuperar_acesso_bloqueado(page):
                registrar_erro("Login: acesso bloqueado após 'Entrar com gov.br' — recuperação falhou.")
                return _abortar(p, context)

        if _ja_logado(page):
            print("  -> Login concluído após captcha gov.br.")

        # --- Clicar em "Seu certificado digital" ---
        MAX_TENTATIVAS_CERT = 3
        for tentativa in range(1, MAX_TENTATIVAS_CERT + 1):
            print(f"[cert] Tentativa {tentativa}/{MAX_TENTATIVAS_CERT}...")

            if _ja_logado(page):
                print("  -> Já logado no início da tentativa. Saindo do loop.")
                break

            # Página de erro do SSO ANTES de procurar o botão.
            #
            # Sem isto a automação caça "Seu certificado digital" dentro de uma
            # tela de 408/404, onde ele legitimamente não existe, e reporta
            # "botão não encontrado" — mandando quem lê investigar o seletor,
            # que é o lugar errado. Foi o que aconteceu em 08/09/2026 às
            # 15:31:38 e 15:32:07.
            erro_antes = pagina_de_erro_http(page)
            if erro_antes:
                print(f"[cert] SSO respondeu HTTP {erro_antes} — não há tela de "
                      "certificado para procurar.")
                if tentativa == MAX_TENTATIVAS_CERT:
                    registrar_erro(
                        f"Login: SSO respondeu HTTP {erro_antes} antes da "
                        "escolha do certificado.")
                    return _abortar(p, context)
                if not _refazer_entrada_govbr(page):
                    registrar_erro(
                        "Login: não foi possível refazer a entrada pelo gov.br.")
                    return _abortar(p, context)
                continue

            if not _clicar_certificado(page):
                registrar_erro("Login: botão 'Seu certificado digital' não encontrado.")
                if tentativa == MAX_TENTATIVAS_CERT:
                    print("[cert] Botão não encontrado após todas as tentativas. Abortando.")
                    try:
                        shot = str(project_dir / "_debug_cert_button.png")
                        page.screenshot(path=shot, full_page=True)
                        print("     screenshot de debug gravado.")
                    except Exception:
                        pass
                    return _abortar(p, context)
                # RECOMEÇAR É REFAZER O CAMINHO, não só recarregar.
                #
                # Antes isto fazia `goto(SERVICOS_RF_URL)` e caía direto no
                # `continue` — voltava para a HOME do portal e procurava ali o
                # botão "Seu certificado digital", que só existe DEPOIS de
                # clicar em "Entrar com gov.br". As tentativas 2 e 3 eram
                # perdidas por construção, e o sintoma é exatamente o relatado:
                # "ficou nessa tela inicial, sem tentativa nova".
                print("  -> Refazendo a entrada pelo gov.br e tentando novamente...")
                if not _refazer_entrada_govbr(page):
                    registrar_erro(
                        "Login: não foi possível refazer a entrada pelo gov.br.")
                    return _abortar(p, context)
                continue

            # Base do prazo de `_destravar_botao_certificado`. Medido do CLIQUE,
            # não do início da espera: entre um e outro ainda roda a checagem de
            # captcha, que sozinha leva ~8s.
            t_clique_cert = time.monotonic()

            # Fallback: se a policy de auto-seleção não está ativa, o Chrome exibe a
            # janela nativa "Selecione um certificado". pywinauto seleciona o cert
            # correto pelo serial/CN e clica OK. Roda em thread porque o clique acima
            # pode bloquear até a janela ser resolvida.
            if usar_windows_store and not policy_ok and _CERT_DIALOG_OK:
                _cn = os.getenv("CERT_SUBJECT_CN", "").strip()
                threading.Thread(
                    target=_selecionar_cert_dialog,
                    args=(_cn, cert_serial),
                    # `perfil` escopa a busca ao processo DESTE Chrome. Sem
                    # ele a varredura olha o desktop inteiro — e em 10/09/2026
                    # casou com a janela do chat onde o problema estava sendo
                    # discutido, porque as palavras do diálogo estavam na tela.
                    kwargs={"timeout": 90.0, "perfil": user_data_dir},
                    daemon=True,
                ).start()
            elif usar_windows_store and tentativa == 1:
                print("[cert] Policy de auto-seleção ativa — Chrome escolhe o certificado sozinho.")

            try:
                page.wait_for_load_state("domcontentloaded", timeout=20_000)
            except Exception:
                pass
            print("  -> certificado apresentado; navegação seguiu.")

            if _ja_logado(page):
                print("  -> Login realizado sem captcha.")
                break

            # --- Resolver captcha caso apareça após o clique no certificado ---
            if not _try_solve_captcha(page, f"captcha-pos-cert-t{tentativa}"):
                print(f"[captcha] tentativa {tentativa}: falhou ao resolver captcha.")

            if _ja_logado(page):
                print("  -> Login realizado após captcha.")
                break

            # Verifica bloqueio após captcha do certificado
            if _acesso_bloqueado(page):
                print(f"[cert-t{tentativa}] Acesso bloqueado. Tentando recuperar...")
                if not _recuperar_acesso_bloqueado(page):
                    if tentativa == MAX_TENTATIVAS_CERT:
                        registrar_erro("Login: acesso bloqueado após certificado — recuperação esgotada.")
                        return _abortar(p, context)
                continue

            # Aguarda redirecionamento final (até SEGUNDOS_ESPERA_REDIRECIONAMENTO)
            print("Aguardando redirecionamento final para receita.fazenda.gov.br "
                  f"(até {SEGUNDOS_ESPERA_REDIRECIONAMENTO}s)...")
            # O erro do SSO precisa SAIR do laço carregando o motivo, e não só
            # interrompê-lo: um `break` seco cairia no caminho de sucesso e a
            # automação anunciaria "login concluído" olhando uma tela de erro —
            # que é pior do que a espera cega que ele veio corrigir.
            erro_sso = ""
            destravou = False
            captchas_tardios = 0
            for _seg in range(SEGUNDOS_ESPERA_REDIRECIONAMENTO):
                if _seg % 3 == 0:
                    print(f"  -> ({_seg + 1}s) aguardando redirecionamento | "
                          f"host={host_da_url(page.url)}")
                if _ja_logado(page):
                    print("  -> Redirecionamento confirmado.")
                    break
                # Numa página de erro do SSO não há o que esperar: nenhum
                # seletor do portal existe ali. Sem isto a automação gasta os
                # 60 s inteiros contra uma tela que já respondeu, e o log só
                # mostra "aguardando redirecionamento" repetido — que foi o que
                # o Jean descreveu como "a automação se perde".
                # A cada 3s o corpo entra na conta — a variante estilizada do
                # 404 tem titulo legitimo e so o corpo a distingue. Mesma
                # cadencia do `_limite_de_dispositivos` abaixo, pela mesma
                # razao: e a checagem cara.
                erro_sso = pagina_de_erro_http(page, inspecionar_corpo=(_seg % 3 == 0))
                if erro_sso:
                    print(f"  -> Página de erro do SSO (HTTP {erro_sso}) — "
                          "não adianta esperar.")
                    break

                # A APLICAÇÃO DA RECEITA ESTOUROU — 12/11/2026.
                #
                # O gov.br autenticou e devolveu o código; quem quebrou
                # foi o callback deles. Sem esta checagem o laço gasta os
                # 60s e depois reporta «botão não encontrado», mandando
                # quem lê investigar seletor — o lugar errado.
                #
                # Mesma cadência de 3s do `erro_sso`: ler o corpo custa
                # uma ida ao navegador.
                if _seg % 3 == 0:
                    _req_id = erro_da_aplicacao_rf(page)
                    if _req_id:
                        print(f"  -> A aplicação da Receita devolveu ERRO "
                              f"no retorno do gov.br (Request ID "
                              f"{_req_id}). Não é a nossa sessão: é o "
                              f"servidor deles. Esperar não resolve.")
                        registrar_erro(
                            f"Login: a Receita estourou no callback do "
                            f"gov.br. Request ID {_req_id}")
                        break

                # `chromewebdata` é a página de erro DO CHROME, não do SSO.
                #
                # `pagina_de_erro_http` lê o título que o servidor devolveu, e
                # aqui não houve resposta nenhuma: a navegação morreu na rede
                # ou no handshake TLS. Nenhum seletor do portal vai aparecer,
                # nunca — esperar é esperar por nada.
                #
                # Medido em 10/09/2026, RUN-1e369205, C. CARVALHO GENEROSO: o
                # diálogo do certificado não foi lido a tempo, o certificado
                # nunca foi apresentado, e o handshake caiu. O host aparecia em
                # TODAS as sessenta linhas do laço, e nada olhava para ele:
                #
                #     -> (1s) aguardando redirecionamento | host=chromewebdata
                #     ... sessenta vezes ...
                #     -> Timeout aguardando o portal autenticado.
                #
                # Sai com motivo, e não com `break` seco, para não cair no
                # caminho de sucesso anunciando login concluído contra uma tela
                # de erro — a mesma razão que o `erro_sso` acima já documenta.
                # O portal derrubou a sessao do certificado e mandou o
                # navegador para uma URL que nao existe. Ver
                # `sessao_derrubada_pelo_portal`.
                derrubada = sessao_derrubada_pelo_portal(page)
                if derrubada:
                    erro_sso = f"portal descartou a sessao do certificado (codErro={derrubada})"
                    print(f"  -> Portal derrubou a sessao do certificado "
                          f"(codErro={derrubada}) e a URL de retorno e 404. "
                          "Refazendo a entrada em vez de esperar.")
                    break

                if host_da_url(page.url) == "chromewebdata":
                    erro_sso = "erro de rede do Chrome (certificado não apresentado?)"
                    print("  -> Página de erro do Chrome — a navegação nem "
                          "chegou ao servidor. Não adianta esperar.")
                    break

                # A tarja de dispositivos aparece AQUI, e não só na home.
                #
                # Medido em 09/09/2026, run 454a82dc: a checagem na primeira
                # navegação passou limpa, o gov.br e o certificado seguiram, e a
                # tarja surgiu no retorno — com a automação contando "(18s)
                # aguardando redirecionamento" contra uma tela que já tinha
                # respondido não. Sessenta segundos por tentativa, três
                # tentativas, e no fim um erro genérico de redirecionamento que
                # não menciona dispositivo nenhum.
                #
                # A cada 3s, e não a cada 1s: `inner_text("body")` não é de
                # graça, e a tarja não some sozinha — atrasar a deteção em dois
                # segundos não custa nada perto dos 180 que ela evita.
                if _seg % 3 == 0 and _limite_de_dispositivos(page):
                    print("  -> gov.br: limite de dispositivos conectados no "
                          "retorno do certificado. Encerrando.")
                    _abortar(p, context, pausar=True, page=page)
                    raise LimiteDeDispositivosGovBr(
                        "gov.br recusou: número máximo de dispositivos "
                        "conectados simultaneamente com esta conta. Desconecte "
                        "um dispositivo em acesso.gov.br (Meus dispositivos "
                        "conectados) ou aguarde as sessões antigas expirarem.")

                # Captcha TARDIO: o clique no certificado dispara um hCaptcha
                # que aparece 15-19s depois — fora da janela de ~10s da checagem
                # `captcha-pos-cert`, que por isso dizia "Nenhum captcha na
                # página" com o desafio chegando logo em seguida. Ver
                # `SEGUNDOS_BOTAO_CERTIFICADO_PARADO`. A cada 2s, porque
                # `captcha_presente` pode custar ~1s quando não há desafio.
                if (_seg % 2 == 1 and captchas_tardios < MAX_CAPTCHAS_TARDIOS
                        and captcha_presente(page)):
                    captchas_tardios += 1
                    print(f"  -> hCaptcha apareceu "
                          f"{time.monotonic() - t_clique_cert:.0f}s depois do "
                          "clique no certificado — resolvendo.")
                    _try_solve_captcha(page, f"captcha-tardio-t{tentativa}")
                    continue

                if not destravou and _destravar_botao_certificado(
                        page, time.monotonic() - t_clique_cert):
                    destravou = True
                time.sleep(1)
            else:
                # Passou o prazo sem o portal autenticar. NÃO espera mais, nem
                # refaz a entrada do zero: RECARREGA a página parada e reavalia
                # o estado REAL — foi o que destravou o 404 medido em
                # 21/09/2026, com o portal já autenticado por trás.
                print(f"  -> Portal não autenticou em "
                      f"{SEGUNDOS_ESPERA_REDIRECIONAMENTO}s — recarregando a "
                      "página parada.")
                try:
                    page.reload(wait_until="domcontentloaded", timeout=30_000)
                except Exception:  # noqa: BLE001 — reload best-effort; o estado abaixo decide
                    print("  -> Falha ao recarregar; reavaliando o estado atual.")
                estado = _aguardar_logado_ou_botao(
                    page, SEGUNDOS_REAVALIACAO_POS_RELOAD)
                if estado == "logado":
                    # O caso de 21/09: recarregou e o portal já estava
                    # autenticado, pronto para representar. Segue sem caçar o
                    # botão de certificado, que aqui seria uma etapa ATRÁS.
                    print("  -> Após recarregar: portal autenticado. Seguindo.")
                    break
                # TERCEIRA checagem da tarja de dispositivos — e ela existe
                # porque as duas anteriores deixaram de bastar quando o laço
                # caiu de 60s para 10s: a tarja pode chegar DEPOIS do prazo, e
                # aí nenhuma das checagens de dentro do laço a viu. Sem isto a
                # automação gasta as tentativas restantes procurando o botão de
                # certificado contra uma tela que já disse NÃO, e aborta por
                # "botão não encontrado" — o motivo errado, que é exatamente a
                # queixa que as duas primeiras checagens vieram corrigir.
                if _limite_de_dispositivos(page):
                    print("  -> gov.br: limite de dispositivos conectados "
                          "(visto após o recarregamento). Encerrando o "
                          "navegador.")
                    _abortar(p, context, pausar=True, page=page)
                    raise LimiteDeDispositivosGovBr(
                        "gov.br recusou: número máximo de dispositivos "
                        "conectados simultaneamente com esta conta. Desconecte "
                        "um dispositivo em acesso.gov.br (Meus dispositivos "
                        "conectados) ou aguarde as sessões antigas expirarem.")
                print(f"  -> Após recarregar: estado="
                      f"{estado or 'indefinido'} (portal não autenticado).")
                if tentativa == MAX_TENTATIVAS_CERT:
                    registrar_erro("Login: redirecionamento após o certificado não ocorreu.")
                    try:
                        shot = str(project_dir / "_debug_pos_cert.png")
                        page.screenshot(path=shot, full_page=True)
                        print("     screenshot de debug gravado.")
                    except Exception:
                        pass
                    return _abortar(p, context)
                continue

            if erro_sso:
                # Página de erro é tentativa PERDIDA, não login concluído. O
                # fluxo é o mesmo do timeout: repete enquanto houver tentativa,
                # e só então desiste — com o CÓDIGO no log, que é o que separa
                # "o SSO recusou" de "o portal demorou".
                if tentativa == MAX_TENTATIVAS_CERT:
                    registrar_erro(
                        f"Login: SSO respondeu HTTP {erro_sso} no fluxo de "
                        "autorização.")
                    return _abortar(p, context)
                print(f"  -> Nova tentativa após HTTP {erro_sso} "
                      f"({tentativa}/{MAX_TENTATIVAS_CERT}).")
                continue
            break

        print("Login nos Serviços RF concluído.")
        logado = True

        # A confirmação da janela de certificado pode ter tirado o Chrome de
        # maximizado — ver `garantir_janela_maximizada`.
        garantir_janela_maximizada(page)

        # Fecha popups que podem surgir ao cair no portal autenticado (tour de boas-vindas)
        _fechar_popups_iniciais(page)

        # --- Representar CNPJ como Procurador (se informado) ---
        if cnpj:
            # Tour guiado por passos (rodapé com "Pular Tutorial", classe skip-tutorial)
            # pode estar ativo sobre a etapa de Representação — pula se existir.
            try:
                skip_tour = page.locator('a.skip-tutorial').first
                if skip_tour.is_visible(timeout=3_000):
                    skip_tour.click()
                    print("[popup] Tour guiado pulado (skip-tutorial).")
            except Exception:
                pass

            print("Representando o perfil PJ como Procurador...")
            # Sem representacao confirmada NAO ha pagina utilizavel: devolve-la
            # levaria a automacao a consultar a API com o perfil pessoal e
            # receber 401 — que foi o desfecho da run do QA. A excecao tipada
            # sobe; o `except` abaixo encerra o Playwright antes de propagar.
            _representar_cnpj_procurador(
                page, cnpj,
                on_manual_challenge=on_manual_challenge,
                prazo_intervencao_s=prazo_intervencao_s,
                esperas_bloqueio_ms=esperas_bloqueio_ms,
                log=log)
    except DESFECHOS_COM_SESSAO_VIVA as e:
        # O LOGIN passou; só a representação não fechou. A sessão gov.br está
        # de pé e serve a PRÓXIMA empresa do mesmo certificado.
        #
        # Abortar aqui é o que transforma "perdi uma empresa" em "perdi um
        # dispositivo". Medido em 11/09/2026, RUN-385b9699:
        #
        #     11:05:16  LEONARDO VIEIRA  -> Lançando Chrome   (login 1)
        #     11:07:45  LINHARES & CIA   -> Lançando Chrome   (login 2)
        #     11:10:10  dispositivos_maximo
        #
        # A LEONARDO caiu num captcha que não se automatiza, a sessão foi
        # descartada, e a empresa seguinte pagou outro login — outro
        # dispositivo no gov.br. Três desses derrubam a run inteira.
        #
        # O runner SEMPRE esperou isto. O `except CaptchaHumano` dele diz, em
        # bom português: "A sessão sobrevive: o captcha barrou esta empresa,
        # não o login, e as seguintes do mesmo certificado ainda a aproveitam".
        # Ele só nunca recebeu o que esperava.
        #
        # A página NÃO é devolvida como utilizável — isso continua valendo, e
        # é o que o comentário original protegia: sem representação confirmada,
        # consultar com o perfil pessoal dá 401. A sessão vai ANEXADA À
        # EXCEÇÃO, e quem trata decide. Mesma convenção que `SemProcuracao` já
        # usa do lado do runner.
        e.sessao = (p, context, page)
        raise
    except Exception:
        # Sair antes de fechar — ver `AO_DESCARTAR_SESSAO` acima.
        _sair_antes_de_desistir(ao_descartar_sessao, logado, p, context, page)
        # E encerrar o Playwright, ou a tentativa seguinte morre com
        # 'Sync API inside the asyncio loop'.
        _abortar(p, context)
        raise

    return p, context, page
