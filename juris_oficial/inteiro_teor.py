# -*- coding: utf-8 -*-
"""Inteiro teor de um julgado: baixa o documento do link que a pesquisa devolveu,
extrai o texto e confere, trecho a trecho, a literalidade do que se vai citar.

Por que existe: os links do STJ e do STF não abrem por requisição comum (WebFetch,
curl, requests), e quem só tinha a ementa da pesquisa ficava sem o inteiro teor.
Medido em 03/11/2026:
  - STJ, acórdão (scon.stj.jus.br/SCON/GetInteiroTeorDoAcordao): o Cloudflare devolve
    403; o PDF sai pela aba do SCON do navegador próprio, a mesma da pesquisa;
  - STF (portal.stf.jus.br/jurisprudencia/obterInteiroTeor.asp, que redireciona para
    redir.stf.jus.br/paginadorpub): o WAF da AWS devolve 202 com desafio; o PDF sai
    por aba do navegador próprio aberta no endereço final;
  - STJ, monocrática (processo.stj.jus.br/processo/monocraticas/decisoes): abre por
    requisição comum, mas a página só aponta o documento (decisões -> "mediado" ->
    /processo/dj/documento/, PDF);
  - eproc (TNU, TRF2, TRF4, TRF6 e suas TRs/TRUs): requisição comum, HTML;
  - TRF3 (web.trf3.jus.br/acordaos/Acordao/PesquisarDocumento): a página aponta cada
    acórdão em BuscarDocumentoPje/<id>, HTML;
  - TRF1, TR1 e TRU1 vindos do DJEN: o link é do PJe, que pede captcha; o texto integral
    é o da própria publicação no DJEN, achada pelo número do processo;
  - sem documento: TRF5 (a Julia não dá link; o texto vem no resultado) e a base antiga
    do CJF (o link é só a página inicial da consulta pública do PJe).

Os arquivos ficam em %LOCALAPPDATA%\\juris-oficial\\inteiro-teor por 30 dias: ler de
novo o mesmo link (outra parte do texto, outro trecho) não baixa outra vez.
"""
import hashlib
import json
import os
import re
import shutil
import threading
import time
import unicodedata
import urllib.parse
from bisect import bisect_right
from dataclasses import asdict, dataclass, field
from io import BytesIO

from . import navegador, stj
from .comum import texto as html_para_texto

PASTA = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "juris-oficial", "inteiro-teor")
VALIDADE_DIAS = 30
VERSAO_EXTRACAO = "1"  # mudou a extração do texto? suba: o cache antigo deixa de valer
MAX_DOCUMENTOS = 5
# página de desafio (Cloudflare, WAF da AWS): curta, com uma destas marcas
DESAFIO = ("just a moment", "um momento", "verify that you're not a robot", "challenge-platform",
           "cf-chl-", "awswaf", "gokuprops")
# páginas que só APONTAM o documento: (endereço da página, regex do endereço do documento)
SALTOS = [
    (r"processo\.stj\.jus\.br/processo/monocraticas/decisoes",
     r"AbreDocumento\('(/processo/dj/documento/mediado/\?[^']+)'\)"),
    (r"processo\.stj\.jus\.br/processo/dj/documento/mediado",
     r"""src=['"](/processo/dj/documento/\?[^'"]+)['"]"""),
    (r"web\.trf3\.jus\.br/acordaos/Acordao/PesquisarDocumento",
     r'href="(/acordaos/Acordao/BuscarDocumentoPje/\d+)"'),
]
SIGLAS = {"scon.stj.jus.br": "STJ", "processo.stj.jus.br": "STJ", "portal.stf.jus.br": "STF",
          "redir.stf.jus.br": "STF", "jurisprudencia.stf.jus.br": "STF", "eproctnu-jur.cjf.jus.br": "TNU",
          "eproc.trf2.jus.br": "TRF2", "web.trf3.jus.br": "TRF3", "www.trf3.jus.br": "TRF3",
          "jurisprudencia.trf4.jus.br": "TRF4", "eproc-jur.trf6.jus.br": "TRF6",
          "pje2g.trf1.jus.br": "TRF1", "pje1g.trf1.jus.br": "TRF1"}


@dataclass
class Documento:
    link: str
    url: str = ""                                   # de onde o texto veio (último salto)
    tipo: str = ""                                  # pdf | html | djen
    via: str = ""                                   # requisição comum | navegador próprio | DJEN
    paginas: list = field(default_factory=list)     # texto de cada página (PDF) ou documento
    rotulos: list = field(default_factory=list)     # "pág. 1"... ou "documento 1"
    arquivos: list = field(default_factory=list)
    aviso: str = ""
    erro: str = ""


# ---------------------------------------------------------------------------
# Download
# ---------------------------------------------------------------------------
def _host(url):
    return (urllib.parse.urlsplit(url).hostname or "").lower()


def _desafio(status, ctype, dados):
    if status in (202, 403, 429, 503):
        return True
    if dados[:4] == b"%PDF" or "html" not in (ctype or "").lower() or len(dados) > 60000:
        return False
    cabeca = dados[:20000].decode("latin-1", "replace").lower()
    return any(m in cabeca for m in DESAFIO)


def _requisicao(url):
    from curl_cffi import requests as creq  # o TLS de navegador passa o Akamai do TRF3
    r = creq.get(url, impersonate="chrome", timeout=60, allow_redirects=True)
    return r.status_code, r.headers.get("content-type", ""), str(r.url), r.content


def _pela_aba_do_scon(url):
    """STJ: a aba do SCON da pesquisa já passou o Cloudflare; o PDF sai de dentro dela."""
    with stj._trava, navegador.em_uso():
        for tentativa in (1, 2):
            try:
                st, ct, final, dados = stj._abrir().baixar(url)
                if st == 200 and not _desafio(st, ct, dados):
                    return st, ct, final, dados
                raise RuntimeError("SCON devolveu %s" % st)
            except Exception:
                stj._descartar()
                if tentativa == 2:
                    raise


_abas = {}                      # origem -> Aba, reaproveitada enquanto o navegador vive
_trava_abas = threading.Lock()


def _pelo_navegador(url):
    """Abre o próprio endereço numa aba (o desafio do WAF roda e grava o cookie) e baixa
    de dentro dela, na mesma origem."""
    p = urllib.parse.urlsplit(url)
    origem = "%s://%s" % (p.scheme, p.netloc)
    with _trava_abas, navegador.em_uso():
        aba = _abas.get(origem)
        if aba is not None and aba.valida():
            try:
                st, ct, final, dados = aba.baixar(url)
                if st == 200 and not _desafio(st, ct, dados):
                    return st, ct, final, dados
            except Exception:
                pass
        else:
            aba = _abas[origem] = navegador.Aba()
        try:
            aba.ir(url, espera=45)
        except Exception:
            pass  # PDF aberto no visualizador ou desafio recarregando: a checagem é o download
        ultimo = (0, "", url, b"")
        fim = time.time() + 45
        while time.time() < fim:
            try:
                ultimo = aba.baixar(url)
                if ultimo[0] == 200 and not _desafio(*ultimo[:2], ultimo[3]):
                    return ultimo
            except Exception:
                pass
            time.sleep(3)
        aba.fechar()
        _abas.pop(origem, None)
        return ultimo


def _baixar(url):
    """(status, content-type, url final, bytes, via)"""
    if _host(url) == "scon.stj.jus.br":
        return _pela_aba_do_scon(url) + ("navegador próprio (aba do SCON)",)
    final = url
    try:
        st, ct, final, dados = _requisicao(url)
        if st == 200 and not _desafio(st, ct, dados):
            return st, ct, final, dados, "requisição comum"
    except Exception:
        pass
    return _pelo_navegador(final or url) + ("navegador próprio",)


def _saltos(url, html):
    for rx_pagina, rx_doc in SALTOS:
        if re.search(rx_pagina, url):
            vistos, saida = set(), []
            for alvo in re.findall(rx_doc, html):
                absoluto = urllib.parse.urljoin(url, alvo.replace("&amp;", "&"))
                q = urllib.parse.parse_qs(urllib.parse.urlsplit(absoluto).query)
                chave = (q.get("sequencial") or [absoluto])[0]  # a mesma decisão vem com e sem "&tipo=0"
                if chave not in vistos:
                    vistos.add(chave)
                    saida.append(absoluto)
            return saida
    return []


# ---------------------------------------------------------------------------
# Texto
# ---------------------------------------------------------------------------
def _texto_pdf(dados):
    try:
        from pypdf import PdfReader
    except ImportError:
        raise RuntimeError("falta o pacote pypdf, que lê o PDF: rode `python -m pip install pypdf` "
                           "(ou o instalar.ps1 de novo) e reinicie o Claude")
    paginas = []
    for pg in PdfReader(BytesIO(dados)).pages:
        simples = pg.extract_text() or ""
        try:
            layout = pg.extract_text(extraction_mode="layout") or ""
        except Exception:  # noqa: BLE001
            layout = ""
        # Medido em 03/11/2026 contra o PyMuPDF: o modo simples COLA palavras na quebra de
        # linha do texto justificado (monocrática do STJ: "em favorde", 393 divergências em
        # 1.939 palavras); o modo layout não cola (6), mas PERDE o corpo do PDF do STF. Fica,
        # página a página, o que tiver mais palavras.
        t = layout if len(layout.split()) > len(simples.split()) * 1.01 else simples
        t = "\n".join(re.sub(r"[ \t]{2,}", " ", lin).strip() for lin in t.splitlines())
        paginas.append(re.sub(r"\n{3,}", "\n\n", t).strip())
    return paginas


def _decodificar(ctype, dados):
    m = re.search(r"charset=\s*([\w-]+)", ctype or "", re.I)
    enc = m.group(1) if m else None
    if not enc:
        mb = re.search(rb"""charset=["']?([\w-]+)""", dados[:4000], re.I)
        enc = mb.group(1).decode("ascii") if mb else "utf-8"
    for e in (enc, "utf-8", "latin-1"):
        try:
            return dados.decode(e)
        except (LookupError, UnicodeDecodeError):
            continue
    return dados.decode("latin-1", "replace")


def _nome(link, chave, i, ext):
    return "%s-inteiro-teor-%s-%d.%s" % (SIGLAS.get(_host(link), "julgado"), chave[:10], i, ext)


def _djen(link, processo, chave):
    digitos = re.sub(r"\D", "", processo or "")
    if len(digitos) != 20:
        return Documento(link, erro=(
            "Link do PJe da 1ª Região (acórdão do TRF1, TR1 ou TRU1 vindo do DJEN): o PJe pede captcha. "
            "Chame de novo com processo=<número do processo, como aparece no título do julgado>: o texto "
            "integral sai da própria publicação no DJEN."))
    from . import djen
    x = (urllib.parse.parse_qs(urllib.parse.urlsplit(link).query).get("x") or [""])[0]
    itens = (djen._get({"numeroProcesso": digitos, "itensPorPagina": 100, "pagina": 1}) or {}).get("items") or []
    alvo = [it for it in itens if x and x in (it.get("link") or "")]
    if not alvo:
        return Documento(link, erro=("O DJEN tem %d publicação(ões) do processo %s, nenhuma com este link. "
                                     "Confira o número do processo." % (len(itens), processo)))
    it = alvo[0]
    t = it.get("texto") or ""
    if re.search(r"<(?:p|br|div)\b", t, re.I):
        t = html_para_texto(t)
    os.makedirs(PASTA, exist_ok=True)
    arquivo = os.path.join(PASTA, _nome(link, chave, 1, "txt"))
    with open(arquivo, "w", encoding="utf-8") as f:
        f.write(t)
    data = it.get("data_disponibilizacao") or ""
    if len(data) == 10 and data[4] == "-":
        data = "%s/%s/%s" % (data[8:], data[5:7], data[:4])
    return Documento(link, url="%s?numeroProcesso=%s" % (djen.API, digitos), tipo="djen",
                     via="DJEN (publicação do inteiro teor)", paginas=[t.strip()],
                     rotulos=["publicação no DJEN de %s" % data], arquivos=[arquivo])


def _obter(link, processo, chave):
    if "ConsultaDocumento/listView.seam" in link and "x=" in link:
        return _djen(link, processo, chave)
    if re.search(r"/consultapublica/ConsultaPublica/listView\.seam/?$", link):
        return Documento(link, erro=(
            "Este link é só a página inicial da consulta pública do PJe (julgado da base antiga do CJF): "
            "não aponta o documento, e o PJe pede captcha. O texto disponível é o que veio na pesquisa."))
    os.makedirs(PASTA, exist_ok=True)
    doc = Documento(link)
    partes = []  # (paginas, é_pdf) de cada documento obtido
    fila = [link]
    for _ in range(4):  # página -> página -> documento: no máximo três saltos
        proxima = []
        for url in fila:
            st, ct, final, dados, via = _baixar(url)
            if st != 200 or _desafio(st, ct, dados):
                doc.erro = ("O sítio devolveu HTTP %s%s a %s, mesmo pelo navegador próprio."
                            % (st, " (página de desafio anti-robô)" if st == 200 else "", final))
                continue
            if dados[:4] == b"%PDF":
                paginas, ext = _texto_pdf(dados), "pdf"
                if not any(paginas):
                    doc.aviso = "PDF sem camada de texto (digitalizado): o arquivo está salvo, mas a leitura exige OCR."
            else:
                html = _decodificar(ct, dados)
                saltos = _saltos(final, html)
                if saltos:
                    proxima += saltos
                    continue
                paginas, ext = [html_para_texto(html)], "html"
            partes.append((paginas, ext == "pdf"))
            arq = os.path.join(PASTA, _nome(link, chave, len(partes), ext))
            with open(arq, "wb") as f:
                f.write(dados)
            doc.arquivos.append(arq)
            doc.tipo = doc.tipo or ext
            doc.via, doc.url = via, final
        fila = proxima[:MAX_DOCUMENTOS - len(partes)]
        if not fila:
            break
    if not partes:
        doc.erro = doc.erro or "O link não levou a nenhum documento (a página não aponta inteiro teor)."
        return doc
    doc.erro = ""
    varios = len(partes) > 1
    for k, (paginas, pdf) in enumerate(partes, 1):
        doc.paginas += paginas
        for i in range(len(paginas)):
            rot = ("pág. %d" % (i + 1)) if pdf else ""
            if varios:
                rot = "documento %d%s" % (k, (", " + rot) if rot else "")
            doc.rotulos.append(rot)
    return doc


def _limpar_cache():
    try:
        limite = time.time() - VALIDADE_DIAS * 86400
        for nome in os.listdir(PASTA):
            p = os.path.join(PASTA, nome)
            if os.path.isfile(p) and os.path.getmtime(p) < limite:
                os.remove(p)
    except OSError:
        pass


def obter(link, processo=""):
    """Documento do link (do cache, se já baixado nos últimos 30 dias)."""
    link = (link or "").strip()
    if not re.match(r"https?://", link):
        return Documento(link, erro="Passe o campo Link do julgado, completo (começando por http).")
    _limpar_cache()
    chave = hashlib.sha1(("%s|%s|%s" % (link, re.sub(r"\D", "", processo or ""), VERSAO_EXTRACAO))
                         .encode("utf-8")).hexdigest()[:16]
    meta = os.path.join(PASTA, "%s.json" % chave)
    try:
        with open(meta, encoding="utf-8") as f:
            doc = Documento(**json.load(f))
        if doc.arquivos and all(os.path.exists(a) for a in doc.arquivos):
            return doc
    except (OSError, ValueError, TypeError):
        pass
    try:
        doc = _obter(link, processo, chave)
    except Exception as e:  # noqa: BLE001
        return Documento(link, erro="%s: %s" % (type(e).__name__, e))
    if doc.paginas and not doc.erro:
        try:
            with open(meta, "w", encoding="utf-8") as f:
                json.dump(asdict(doc), f, ensure_ascii=False)
        except OSError:
            pass
    return doc


def copiar(doc, pasta):
    """Cópia dos arquivos originais em `pasta` (criada se não existir)."""
    os.makedirs(pasta, exist_ok=True)
    saida = []
    for a in doc.arquivos:
        destino = os.path.join(pasta, os.path.basename(a))
        shutil.copy2(a, destino)
        saida.append(destino)
    return saida


# ---------------------------------------------------------------------------
# Leitura e conferência
# ---------------------------------------------------------------------------
_DOBRA = str.maketrans({"“": '"', "”": '"', "„": '"', "«": '"', "»": '"', "‘": "'", "’": "'",
                        "–": "-", "—": "-", "\u00ad": ""})


def _indexar(t, dobrar, sem_espaco=False):
    """Texto com os espaços colapsados (ou, com `sem_espaco`, sem nenhum espaço; e, se
    `dobrar`, sem caixa, acento, aspas curvas e travessão) + o mapa de cada caractere
    para a posição original."""
    out, mapa, espaco = [], [], False
    for i, c in enumerate(t):
        if c.isspace():
            if out and not espaco and not sem_espaco:
                out.append(" ")
                mapa.append(i)
            espaco = True
            continue
        espaco = False
        if dobrar:
            c = "".join(x for x in unicodedata.normalize("NFKD", c.translate(_DOBRA))
                        if not unicodedata.combining(x)).lower()
        for x in c:
            out.append(x)
            mapa.append(i)
    return "".join(out), mapa


def _linha(t):
    return re.sub(r"\s+", " ", t).strip()


def _entorno(limpo, a, b, antes=250, depois=250):
    """…contexto⟦trecho⟧contexto…, com os espaços REAIS da fronteira (nada de espaço
    acrescentado em volta das marcas: a conferência é de literalidade)."""
    return "…%s⟦%s⟧%s…" % (re.sub(r"\s+", " ", limpo[max(0, a - antes):a]).lstrip(), _linha(limpo[a:b]),
                           re.sub(r"\s+", " ", limpo[b:b + depois]).rstrip())


def _montar(doc):
    """(texto corrido sem marcas, início de cada página nele)"""
    inicios, partes, pos = [], [], 0
    for p in doc.paginas:
        inicios.append(pos)
        partes.append(p)
        pos += len(p) + 2
    return "\n\n".join(partes), inicios


def _rotulo(doc, inicios, pos):
    i = max(0, bisect_right(inicios, pos) - 1)
    return doc.rotulos[i] if i < len(doc.rotulos) else ""


def _conferir(doc, trecho):
    limpo, inicios = _montar(doc)
    achados = []
    niveis = (
        (False, False, "LITERALMENTE"),
        (False, True, "LITERALMENTE nas letras e na pontuação; só os ESPAÇOS diferem (o PDF costuma "
                      "separar ou juntar letras, como \"S ÃO\": confira no arquivo)"),
        (True, True, "só ignorando caixa, acentos, aspas, travessões e espaços (NÃO é literal)"),
    )
    for dobrar, sem_espaco, nivel in niveis:
        base, mapa = _indexar(limpo, dobrar, sem_espaco)
        alvo = _indexar(trecho, dobrar, sem_espaco)[0].strip()
        if not alvo:
            return "Trecho vazio."
        pos = base.find(alvo)
        while pos >= 0 and len(achados) < 10:
            achados.append((mapa[pos], mapa[pos + len(alvo) - 1] + 1, nivel))
            pos = base.find(alvo, pos + 1)
        if achados:
            break
    linhas = []
    if achados:
        linhas.append("**Trecho encontrado %d vez(es).**" % len(achados))
        for n, (a, b, nivel) in enumerate(achados, 1):
            onde = _rotulo(doc, inicios, a)
            linhas.append("\n### %d.%s confere %s" % (n, (" " + onde + " –") if onde else "", nivel))
            linhas.append(_entorno(limpo, a, b))
        return "\n".join(linhas)
    # não achou: até onde o trecho confere (sem caixa, acento nem espaço) e onde diverge
    base, mapa = _indexar(limpo, True, True)
    palavras = _indexar(trecho, True)[0].strip().split(" ")
    lo, hi = 0, len(palavras)
    while lo < hi:
        meio = (lo + hi + 1) // 2
        if base.find("".join(palavras[:meio])) >= 0:
            lo = meio
        else:
            hi = meio - 1
    if lo < 3:
        return ("**Trecho NÃO encontrado** no documento, nem ignorando caixa, acentos e espaços. Confira se o "
                "julgado é o certo ou procure por um pedaço menor do trecho.")
    prefixo = "".join(palavras[:lo])
    pos = base.find(prefixo)
    a, b = mapa[pos], mapa[pos + len(prefixo) - 1] + 1
    onde = _rotulo(doc, inicios, a)
    resto = _linha(" ".join(_indexar(trecho, False)[0].split(" ")[lo:lo + 12]))
    return ("**Trecho NÃO confere.** As primeiras %d de %d palavras aparecem%s; a divergência começa em "
            "\"%s…\" (do trecho pedido).\n\nNo documento, a partir dali:\n%s"
            % (lo, len(palavras), (" (" + onde + ")") if onde else "", resto, _entorno(limpo, a, b, 150, 400)))


def relatorio(doc, trecho="", inicio=0, limite=30000):
    if doc.erro:
        return "**Inteiro teor não obtido.** %s\n\nLink: %s" % (doc.erro, doc.link)
    limpo, inicios = _montar(doc)
    qtd = ("%d págs." % len(doc.paginas)) if doc.tipo == "pdf" else ("%d documento(s)" % len(doc.paginas))
    cab = ["## Inteiro teor", "- **Link:** %s" % doc.link]
    if doc.url and doc.url != doc.link:
        cab.append("- **Documento lido:** %s" % doc.url)
    cab.append("- **Via:** %s | **Formato:** %s, %s | %s caracteres"
               % (doc.via, doc.tipo.upper(), qtd, format(len(limpo), ",d").replace(",", ".")))
    cab.append("- **Arquivo:** %s" % "; ".join(doc.arquivos))
    if doc.aviso:
        cab.append("\n> %s" % doc.aviso)
    if (trecho or "").strip():
        return "\n".join(cab) + "\n\n" + _conferir(doc, trecho)
    # texto corrido com a marca de cada página, em janelas de `limite` caracteres
    marcado = []
    for i, p in enumerate(doc.paginas):
        marca = ("[%s]\n" % doc.rotulos[i]) if doc.rotulos[i] else ""
        marcado.append(marca + p)
    corpo = "\n\n".join(marcado)
    inicio = max(0, int(inicio))
    fim = min(len(corpo), inicio + max(1000, int(limite)))
    if fim < len(corpo):
        quebra = corpo.rfind("\n", fim - 600, fim)
        fim = quebra if quebra > inicio else fim
    parte = corpo[inicio:fim]
    rodape = ""
    if fim < len(corpo):
        rodape = ("\n\n---\n*Continua: chame de novo com inicio=%d (faltam %s de %s caracteres).*"
                  % (fim, format(len(corpo) - fim, ",d").replace(",", "."),
                     format(len(corpo), ",d").replace(",", ".")))
    return "\n".join(cab) + "\n\n---\n" + parte + rodape
