"""pncp-radar: encontra licitações abertas no PNCP por palavra-chave.

Usa a API pública de consultas do Portal Nacional de Contratações Públicas.
Não precisa de chave de acesso nem de dependências externas.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, dataclass, fields
from datetime import date, timedelta
from pathlib import Path

__version__ = "0.1.0"

URL_BASE = "https://pncp.gov.br/api/consulta"
URL_EDITAL = "https://pncp.gov.br/app/editais"
TAMANHO_PAGINA = 50
MAX_RESPOSTA = 20 * 1024 * 1024

MODALIDADES = {
    1: "Leilão - Eletrônico",
    2: "Diálogo Competitivo",
    3: "Concurso",
    4: "Concorrência - Eletrônica",
    5: "Concorrência - Presencial",
    6: "Pregão - Eletrônico",
    7: "Pregão - Presencial",
    8: "Dispensa de Licitação",
    9: "Inexigibilidade",
    10: "Manifestação de Interesse",
    11: "Pré-qualificação",
    12: "Credenciamento",
    13: "Leilão - Presencial",
}

UFS = (
    "AC AL AM AP BA CE DF ES GO MA MG MS MT PA PB PE PI PR RJ RN RO RR RS SC SE SP TO"
).split()


class ErroPNCP(RuntimeError):
    """A API do PNCP recusou a consulta ou não respondeu."""


def limpar(valor: object) -> str:
    """Texto em uma linha, sem caracteres de controle.

    O conteúdo dos editais é escrito por terceiros. Sem esta limpeza, um código
    escondido no texto poderia controlar o terminal de quem faz a busca.
    """
    texto = " ".join(str(valor or "").split())
    return "".join(c for c in texto if unicodedata.category(c) not in ("Cc", "Cf", "Cs")).strip()


def montar_link(cnpj: object, ano: object, sequencial: object) -> str:
    """Link do edital, só quando as três partes são mesmo números."""
    partes = [str(p) for p in (cnpj, ano, sequencial)]
    if not all(re.fullmatch(r"[0-9]+", p) for p in partes[1:]):
        return ""
    # O CNPJ pode ter letras desde 2026.
    if not re.fullmatch(r"[0-9A-Z]{14}", partes[0]):
        return ""
    return "/".join([URL_EDITAL, *partes])


@dataclass(frozen=True)
class Edital:
    id: str
    objeto: str
    orgao: str
    municipio: str
    uf: str
    modalidade: str
    valor_estimado: float | None
    encerramento: str
    link: str

    @classmethod
    def da_api(cls, dados: dict) -> Edital:
        orgao = dados.get("orgaoEntidade") or {}
        unidade = dados.get("unidadeOrgao") or {}
        valor = dados.get("valorTotalEstimado")
        return cls(
            id=limpar(dados.get("numeroControlePNCP")),
            objeto=limpar(dados.get("objetoCompra")),
            orgao=limpar(orgao.get("razaoSocial")),
            municipio=limpar(unidade.get("municipioNome")),
            uf=limpar(unidade.get("ufSigla")),
            modalidade=limpar(dados.get("modalidadeNome")),
            valor_estimado=valor if isinstance(valor, (int, float)) else None,
            encerramento=limpar(dados.get("dataEncerramentoProposta")),
            link=montar_link(
                orgao.get("cnpj"), dados.get("anoCompra"), dados.get("sequencialCompra")
            ),
        )


# --- Filtro de texto ---------------------------------------------------------


def normalizar(texto: str) -> str:
    """Minúsculas e sem acento, para 'Telessaúde' casar com 'telessaude'."""
    decomposto = unicodedata.normalize("NFKD", texto.lower())
    return "".join(c for c in decomposto if not unicodedata.combining(c))


def compilar_termos(termos: Iterable[str]) -> re.Pattern[str] | None:
    """Casa palavras inteiras. Um * no fim aceita qualquer terminação."""
    padroes = []
    for termo in termos:
        limpo = normalizar(termo).strip()
        prefixo = limpo.endswith("*")
        palavras = limpo.rstrip("*").split()
        if not palavras:
            continue
        corpo = r"\s+".join(map(re.escape, palavras))
        padroes.append(rf"(?<!\w){corpo}" + ("" if prefixo else r"(?!\w)"))
    return re.compile("|".join(padroes)) if padroes else None


# --- API ---------------------------------------------------------------------


class ClientePNCP:
    def __init__(
        self,
        url_base: str = URL_BASE,
        pausa: float = 1.0,
        tentativas: int = 5,
        timeout: float = 60.0,
        dormir: Callable[[float], None] = time.sleep,
    ) -> None:
        if not url_base.startswith(("https://", "http://127.0.0.1:")):
            raise ValueError("url_base precisa começar com https://")
        self.url_base = url_base.rstrip("/")
        self.pausa = pausa
        self.tentativas = tentativas
        self.timeout = timeout
        self._dormir = dormir

    def _get(self, caminho: str, params: dict) -> dict | None:
        url = f"{self.url_base}{caminho}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/json",
                "User-Agent": f"pncp-radar/{__version__}",
            },
        )
        motivo = ""
        for tentativa in range(self.tentativas):
            espera = 2.0 ** (tentativa + 1)
            try:
                # O __init__ só aceita https (ou o servidor local dos testes).
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # nosec B310
                    corpo = resp.read(MAX_RESPOSTA + 1)
                    if len(corpo) > MAX_RESPOSTA:
                        raise ErroPNCP("O PNCP devolveu uma resposta grande demais.")
                    # O PNCP responde 204, sem corpo, quando não há resultado.
                    if resp.status == 204 or not corpo.strip():
                        return None
                    dados = json.loads(corpo)
                    if not isinstance(dados, dict):
                        raise ErroPNCP("O PNCP devolveu um formato inesperado.")
                    return dados
            except urllib.error.HTTPError as erro:
                motivo = f"HTTP {erro.code}"
                if erro.code != 429 and erro.code < 500:
                    detalhe = limpar(erro.read(300).decode("utf-8", "replace"))
                    raise ErroPNCP(f"O PNCP recusou a consulta ({motivo}): {detalhe}") from erro
                pedido = erro.headers.get("Retry-After", "")
                if pedido.isdigit():
                    espera = min(float(pedido), 120.0)
            except (urllib.error.URLError, TimeoutError, ConnectionError) as erro:
                motivo = str(getattr(erro, "reason", erro)) or type(erro).__name__
            except ValueError:
                motivo = "resposta que não é JSON"
            if tentativa < self.tentativas - 1:
                self._dormir(espera)
        raise ErroPNCP(f"O PNCP não respondeu após {self.tentativas} tentativas ({motivo}).")

    def abertas(
        self,
        ate: date,
        uf: str | None = None,
        modalidade: int | None = None,
        max_paginas: int | None = None,
        ao_paginar: Callable[[int, int], None] | None = None,
    ) -> Iterator[Edital]:
        """Percorre as contratações com propostas abertas que encerram até `ate`."""
        params: dict = {"dataFinal": ate.strftime("%Y%m%d"), "tamanhoPagina": TAMANHO_PAGINA}
        if uf:
            params["uf"] = uf
        if modalidade:
            params["codigoModalidadeContratacao"] = modalidade

        pagina = 1
        while True:
            resposta = self._get("/v1/contratacoes/proposta", {**params, "pagina": pagina})
            if not resposta:
                return
            total = resposta.get("totalPaginas") or pagina
            if ao_paginar:
                ao_paginar(pagina, total)
            for item in resposta.get("data") or []:
                yield Edital.da_api(item)
            if pagina >= total or (max_paginas and pagina >= max_paginas):
                return
            pagina += 1
            self._dormir(self.pausa)


def filtrar(
    editais: Iterable[Edital],
    termos: Iterable[str] = (),
    excluir: Iterable[str] = (),
    valor_min: float | None = None,
) -> list[Edital]:
    """Filtra, remove repetidos e ordena pelo prazo mais próximo."""
    inclui, exclui = compilar_termos(termos), compilar_termos(excluir)
    achados: dict[str, Edital] = {}
    for edital in editais:
        texto = normalizar(edital.objeto)
        if inclui and not inclui.search(texto):
            continue
        if exclui and exclui.search(texto):
            continue
        # Valor ausente ou zero costuma ser orçamento sigiloso: não descarta.
        if valor_min and edital.valor_estimado and edital.valor_estimado < valor_min:
            continue
        achados[edital.id or edital.link or edital.objeto] = edital
    return sorted(achados.values(), key=lambda e: (e.encerramento or "9999", e.id))


# --- Memória entre execuções -------------------------------------------------


def ler_vistos(caminho: Path) -> set[str]:
    if not caminho.exists():
        return set()
    try:
        vistos = json.loads(caminho.read_text(encoding="utf-8"))
        if not isinstance(vistos, list):
            raise ValueError("formato inesperado")
    except ValueError as erro:
        raise ErroPNCP(f"Não consegui ler {caminho}: {erro}") from erro
    return set(map(str, vistos))


def gravar_vistos(caminho: Path, vistos: set[str]) -> None:
    temporario = caminho.with_name(caminho.name + ".tmp")
    temporario.write_text(json.dumps(sorted(vistos), indent=0), encoding="utf-8")
    os.replace(temporario, caminho)


# --- Saída -------------------------------------------------------------------


def formatar_valor(valor: float | None) -> str:
    if not valor:
        return "não informado"
    return "R$ " + f"{valor:,.2f}".translate(str.maketrans(",.", ".,"))


def formatar_prazo(iso: str) -> str:
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})(?:T(\d{2}:\d{2}))?", iso)
    if not m:
        return "sem prazo"
    ano, mes, dia, hora = m.groups()
    return f"{dia}/{mes}/{ano}" + (f" {hora}" if hora else "")


def como_texto(editais: list[Edital]) -> str:
    blocos = [
        f"[{formatar_prazo(e.encerramento)}] {e.orgao} ({e.municipio}/{e.uf})\n"
        f"  {e.objeto}\n"
        f"  {e.modalidade} | {formatar_valor(e.valor_estimado)}\n"
        f"  {e.link}"
        for e in editais
    ]
    return "\n\n".join(blocos) or "Nenhum edital encontrado."


def como_markdown(editais: list[Edital]) -> str:
    def celula(texto: str) -> str:
        # Escapa tudo que o Markdown ou o HTML interpretariam.
        texto = texto.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        return re.sub(r"([\\`*_\[\]()|~!])", r"\\\1", texto)

    def com_link(e: Edital) -> str:
        return f"[{celula(e.objeto)}]({e.link})" if e.link else celula(e.objeto)

    linhas = ["| Prazo | Órgão | Objeto | Valor estimado |", "|---|---|---|---|"]
    for e in editais:
        linhas.append(
            f"| {formatar_prazo(e.encerramento)} | {celula(e.orgao)} ({celula(e.uf)}) "
            f"| {com_link(e)} | {formatar_valor(e.valor_estimado)} |"
        )
    return "\n".join(linhas)


def como_csv(editais: list[Edital]) -> str:
    def seguro(valor: object) -> object:
        # Evita que o Excel execute como fórmula um texto vindo do edital.
        return "'" + valor if isinstance(valor, str) and valor[:1] in "=+-@" and valor else valor

    saida = io.StringIO()
    escritor = csv.writer(saida, lineterminator="\n")
    escritor.writerow([f.name for f in fields(Edital)])
    for e in editais:
        escritor.writerow([seguro(v) for v in asdict(e).values()])
    return saida.getvalue().rstrip("\n")


def como_json(editais: list[Edital]) -> str:
    return json.dumps([asdict(e) for e in editais], ensure_ascii=False, indent=2)


FORMATOS = {"texto": como_texto, "md": como_markdown, "csv": como_csv, "json": como_json}


# --- Linha de comando --------------------------------------------------------


def _lista(texto: str) -> list[str]:
    return [t.strip() for t in texto.split(",") if t.strip()]


def _uf(texto: str) -> str:
    uf = texto.strip().upper()
    if uf not in UFS:
        raise argparse.ArgumentTypeError(f"UF desconhecida: {texto}")
    return uf


def _positivo(texto: str) -> int:
    if not texto.isdigit() or int(texto) < 1:
        raise argparse.ArgumentTypeError("use um número inteiro maior que zero")
    return int(texto)


def criar_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="pncp-radar",
        description="Encontra licitações abertas no PNCP por palavra-chave.",
        epilog="Modalidades: " + "; ".join(f"{k}={v}" for k, v in MODALIDADES.items()),
    )
    p.add_argument("termos", type=_lista, help='termos separados por vírgula, ex.: "telemedicina,telessaúde"')
    p.add_argument("--uf", type=_uf, help="sigla do estado, ex.: SP (padrão: Brasil todo)")
    p.add_argument("--dias", type=_positivo, default=30, help="editais que encerram em até N dias (padrão: 30)")
    p.add_argument("--excluir", type=_lista, default=[], help="descarta editais com estes termos")
    p.add_argument("--modalidade", type=int, choices=MODALIDADES, metavar="CODIGO", help="código da modalidade")
    p.add_argument("--valor-min", type=float, help="valor estimado mínimo, em reais")
    p.add_argument("--novos", type=Path, metavar="ARQUIVO", help="mostra só o que não apareceu antes")
    p.add_argument("--formato", choices=FORMATOS, default="texto")
    p.add_argument("--saida", type=Path, metavar="ARQUIVO", help="grava em arquivo em vez de mostrar na tela")
    p.add_argument("--max-paginas", type=_positivo, help="limita as páginas lidas (50 editais cada)")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p


def main(argv: list[str] | None = None, cliente: ClientePNCP | None = None) -> int:
    parser = criar_parser()
    args = parser.parse_args(argv)
    if not args.termos:
        parser.error("informe ao menos um termo")
    cliente = cliente or ClientePNCP()
    lidas = total = 0

    def progresso(pagina: int, paginas: int) -> None:
        nonlocal lidas, total
        lidas, total = pagina, paginas
        print(f"\rLendo o PNCP: página {pagina} de {paginas}", end="", file=sys.stderr, flush=True)

    try:
        vistos = ler_vistos(args.novos) if args.novos else set()
        abertas = cliente.abertas(
            date.today() + timedelta(days=args.dias),
            uf=args.uf,
            modalidade=args.modalidade,
            max_paginas=args.max_paginas,
            ao_paginar=progresso,
        )
        achados = filtrar(abertas, args.termos, args.excluir, args.valor_min)
        if total:
            print(file=sys.stderr)
        if lidas < total:
            print(f"Aviso: li só {lidas} de {total} páginas; pode haver mais editais.", file=sys.stderr)

        editais = [e for e in achados if e.id not in vistos]
        texto = FORMATOS[args.formato](editais)
        if args.saida:
            # O BOM faz o Excel abrir o CSV com os acentos certos.
            codificacao = "utf-8-sig" if args.formato == "csv" else "utf-8"
            args.saida.write_text(texto + "\n", encoding=codificacao)
            print(f"{len(editais)} edital(is) em {args.saida}", file=sys.stderr)
        else:
            print(texto)
        if args.novos:
            gravar_vistos(args.novos, vistos | {e.id for e in achados if e.id})
    except (ErroPNCP, OSError) as erro:
        print(f"\nErro: {erro}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInterrompido.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
