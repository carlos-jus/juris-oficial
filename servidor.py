# -*- coding: utf-8 -*-
"""juris-oficial – servidor MCP de pesquisa de jurisprudência nas fontes OFICIAIS:
STF, STJ, TNU, TRF1 a TRF6, Turmas Recursais e TRUs das seis regiões, e o BNP.

Execução: python servidor.py  (o instalador registra no Claude Code).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mcp.server.fastmcp import FastMCP  # noqa: E402

from juris_oficial import bnp, diagnostico, fontes, inteiro_teor as teor  # noqa: E402
from juris_oficial.comum import markdown  # noqa: E402

mcp = FastMCP("juris-oficial")


@mcp.tool()
def pesquisar_jurisprudencia(busca: str, tribunais: str = "STF,STJ,TNU,TRF1", maximo: int = 5,
                             tipo: str = "acordao", ordem: str = "relevancia", completo: bool = False,
                             classe: str = "", relator: str = "", orgao: str = "") -> str:
    """Pesquisa julgados nas bases OFICIAIS de cada tribunal, em paralelo, e devolve
    ementa LITERAL, órgão, relator, datas e link do inteiro teor de cada um.

    TRIBUNAIS (códigos separados por vírgula; grupos também valem):
      STF, STJ, TNU,
      TRF1, TRF2, TRF3, TRF4, TRF5, TRF6,
      TR1..TR6 (Turmas Recursais da região), TRU1..TRU6 (Turmas Regionais de Uniformização).
      Grupos: SUPERIORES (STF+STJ), TRFS (TRF1-6), JEF (TNU + TRUs), TRS (TR1-6), TRUS (TRU1-6).
      Ex.: "STJ,TRF1,TNU,TRU1,TR1" cobre a 1ª Região no JEF.

    BUSCA SIMPLES (traduzida para a sintaxe de cada base):
      - palavras soltas valem como E: auxílio-doença cessação perícia
      - "expressão exata" entre aspas: "acordo de não persecução penal"
      - conectores e / ou / não: "benefício assistencial" e miserabilidade não idoso
      - parênteses: (BPC ou LOAS) e "renda per capita"
      - curinga no fim da palavra: aposentad$ (ou aposentad*)
      Não passe perguntas em linguagem natural: extraia o instituto e os termos.

    tipo: "acordao" (padrão) ou "monocratica" (STF, STJ, TNU, TRF4, TRF6 e suas TRs/TRUs).
    ordem: "relevancia" (padrão) ou "data" (mais recentes primeiro; STF, STJ, eproc).
    maximo: julgados por tribunal (1-50). completo: true traz a ementa sem corte.
    classe, relator, orgao (opcionais; só nas bases eproc: TNU, TRF2, TRF4, TRF6 e suas
    TRs/TRUs; a TNU não tem o de órgão): filtram pelo nome como a base o escreve, sem
    diferenciar caixa nem acento; quando a base grava o mesmo nome de mais de um jeito
    (com e sem acento, em maiúsculas e não), todas as grafias entram na busca e o aviso
    as lista. Ex.: classe="Agravo de Instrumento", orgao="3ª Turma",
    relator="NOME DO RELATOR". Nome que não existe na base volta como erro, com os mais
    parecidos para corrigir. Nas demais bases o filtro não se aplica e a resposta avisa.

    COBERTURA E LIMITES (medidos em 24/10/2026; rode `listar_fontes` para o mapa):
      - TRF1, TR1 e TRU1: acórdãos recentes (último ano) vêm do DJEN, buscados órgão por
        órgão (42 gabinetes, 103 relatorias de TR, 11 órgãos da TRU) – leva ~50 s; a frase
        mais longa da busca vai ao DJEN e os demais termos são conferidos no texto; data de
        publicação. O acervo anterior vem da base antiga do CJF (TRF1 até fev/2024, TR1 até
        ~ago/2026, TRU1 até ~mar/2025). TRF1 de mar/2024 a abr/2025: NÃO há fonte.
      - TRF5 (Julia): sem data de publicação e sem link do inteiro teor; total limitado a 10.000.
      - eproc (TNU, TRF2, TRF4, TRF6): nas Turmas Recursais, às vezes só a decisão vem no
        resultado – a ementa fica no inteiro teor (Link).
      Resultado ZERO numa fonte com aviso de limite não prova inexistência de julgado.

    Antes de citar em peça: confira a literalidade no inteiro teor com
    `inteiro_teor(link, trecho=...)`. O WebFetch NÃO abre os links do STJ (403 do
    Cloudflare) nem os do STF (desafio do WAF); a `inteiro_teor` abre.
    """
    resultados = fontes.pesquisar(busca, tribunais, max(1, min(int(maximo), 50)), tipo, ordem,
                                  classe=classe, relator=relator, orgao=orgao)
    return "\n".join(markdown(r, completo) for r in resultados)


@mcp.tool()
def inteiro_teor(link: str, trecho: str = "", inicio: int = 0, limite: int = 30000,
                 processo: str = "", salvar_em: str = "") -> str:
    """Baixa e lê o INTEIRO TEOR de um julgado a partir do campo Link que
    `pesquisar_jurisprudencia` devolveu, e confere a literalidade de um trecho.

    Use-a em vez do WebFetch: os links do STJ e do STF não abrem por requisição comum
    (o SCON devolve 403 do Cloudflare; o STF, desafio do WAF). Aqui o documento sai pelo
    navegador próprio do pacote, quando preciso.

    trecho: texto a conferir (ex.: a frase da ementa ou do voto que se vai citar). Em vez
      do texto corrido, devolve cada ocorrência com a página e o entorno, e diz se ela
      confere LITERALMENTE; se só os espaços diferem (o PDF às vezes separa letras: "S ÃO");
      ou só ignorando caixa e acentos (aí NÃO é literal). Se não confere, diz até que
      palavra o trecho bate e mostra o que o documento traz dali em diante.
    inicio, limite: janela do texto corrido, em caracteres (documento longo vem em partes;
      a resposta diz o `inicio` da parte seguinte). Cada página vem marcada: [pág. N].
    processo: número do processo, necessário só nos links do PJe do TRF1 (acórdãos do
      TRF1, TR1 e TRU1 vindos do DJEN): o PJe pede captcha, e o texto integral sai da
      própria publicação no DJEN.
    salvar_em: pasta onde gravar cópia do arquivo original (PDF ou HTML), p. ex. para juntar.

    Cobertura (medida em 03/11/2026): STF e STJ (acórdãos e monocráticas), TNU, TRF2,
    TRF3, TRF4, TRF6 e suas TRs/TRUs, TRF1/TR1/TRU1 do DJEN. Sem documento: TRF5 (a Julia
    não dá link; o texto já vem na pesquisa) e julgados da base antiga do CJF (o link é só
    a página inicial da consulta pública do PJe). O arquivo fica guardado por 30 dias em
    %LOCALAPPDATA%\\juris-oficial\\inteiro-teor: ler outra parte ou outro trecho do mesmo
    link não baixa de novo.
    """
    doc = teor.obter(link, processo)
    saida = teor.relatorio(doc, trecho, max(0, int(inicio)), max(1000, min(int(limite), 100000)))
    if salvar_em and not doc.erro:
        try:
            saida += "\n\n*Cópia gravada em: %s*" % "; ".join(teor.copiar(doc, salvar_em))
        except OSError as e:
            saida += "\n\n*Não foi possível gravar a cópia em %s: %s*" % (salvar_em, e)
    return saida


@mcp.tool()
def buscar_precedentes_qualificados(busca: str = "", orgaos: str = "STF,STJ", tipos: str = "RG,RR,SV,SUM",
                                    numero: str = "", maximo: int = 10) -> str:
    """Precedentes qualificados no Banco Nacional de Precedentes (BNP/CNJ): temas de
    repercussão geral (RG), repetitivos (RR), súmulas vinculantes (SV), súmulas (SUM),
    IRDR, IAC e PUIL, com a questão, a TESE e a situação do tema.

    busca: termos livres (ex.: "acordo de não persecução penal").
    numero: número do tema/súmula (ex.: numero="1098", orgaos="STJ", tipos="RR").
    orgaos: STF, STJ, TST, TNU, TRF1..TRF6, TJs... (separados por vírgula).
    Não traz julgados comuns: para eles, use `pesquisar_jurisprudencia`.
    """
    return markdown(bnp.buscar(busca, orgaos, tipos, max(1, min(int(maximo), 50)), numero), completo=True)


@mcp.tool()
def listar_fontes() -> str:
    """Mapa de cobertura: qual base oficial atende cada código de tribunal, desde quando
    e com que limites. Consulte antes de concluir que "não há julgado"."""
    linhas = ["| Código | Fonte e cobertura |", "|---|---|"]
    linhas += ["| %s | %s |" % (c, d) for c, (d, _) in fontes.FONTES.items()]
    faltam = [c for g in ("TRFS", "TRS", "TRUS") for c in fontes.GRUPOS[g] if c not in fontes.FONTES]
    if faltam:
        linhas.append("\nSem fonte automatizável: %s." % ", ".join(sorted(set(faltam))))
    return "\n".join(linhas)


@mcp.tool()
def diagnostico_fontes(tribunais: str = "TODOS") -> str:
    """Testa cada fonte com uma busca real e mostra se responde, o total e a data do
    julgado mais recente. Use quando uma fonte falhar ou para conferir a instalação."""
    return diagnostico.relatorio(tribunais)


if __name__ == "__main__":
    mcp.run()
