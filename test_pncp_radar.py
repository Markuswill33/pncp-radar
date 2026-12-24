"""Testes contra um servidor local que imita a API do PNCP."""

import csv
import io
import json
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlparse

import pncp_radar as pr


def registro(seq, objeto, encerra="2027-01-10T09:00:00", valor=1000.0):
    return {
        "numeroControlePNCP": f"00394452000103-1-{seq:06d}/2026",
        "sequencialCompra": seq,
        "anoCompra": 2026,
        "objetoCompra": objeto,
        "modalidadeNome": "Pregão - Eletrônico",
        "valorTotalEstimado": valor,
        "dataEncerramentoProposta": encerra,
        "orgaoEntidade": {"cnpj": "00394452000103", "razaoSocial": "PREFEITURA EXEMPLO"},
        "unidadeOrgao": {"municipioNome": "Taubaté", "ufSigla": "SP"},
    }


class ServidorFalso:
    """Devolve as respostas na ordem dada e guarda as consultas recebidas."""

    def __init__(self, *respostas):
        self.respostas = list(respostas)
        self.consultas = []
        fora = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                fora.consultas.append(parse_qs(urlparse(self.path).query))
                status, corpo, cabecalhos = fora.respostas.pop(0)
                self.send_response(status)
                for nome, valor in cabecalhos.items():
                    self.send_header(nome, valor)
                self.end_headers()
                if status != 204:
                    self.wfile.write(corpo.encode())

            def log_message(self, *args):
                pass

        self.http = HTTPServer(("127.0.0.1", 0), Handler)

    def __enter__(self):
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.esperas = []
        self.cliente = pr.ClientePNCP(
            f"http://127.0.0.1:{self.http.server_port}", tentativas=3, dormir=self.esperas.append
        )
        return self

    def __exit__(self, *args):
        self.http.shutdown()
        self.http.server_close()


def ok(*registros, paginas=1):
    return 200, json.dumps({"data": list(registros), "totalPaginas": paginas}), {}


class TestFiltro(unittest.TestCase):
    def filtrar(self, objetos, **kw):
        editais = [pr.Edital.da_api(registro(i, o)) for i, o in enumerate(objetos, 1)]
        return [e.objeto for e in pr.filtrar(editais, **kw)]

    def test_ignora_acento_e_maiuscula(self):
        self.assertEqual(self.filtrar(["Serviço de TELESSAÚDE"], termos=["telessaude"]), ["Serviço de TELESSAÚDE"])

    def test_casa_so_palavra_inteira(self):
        self.assertEqual(self.filtrar(["Compra de tintas"], termos=["tinta"]), [])

    def test_asterisco_aceita_terminacao(self):
        self.assertEqual(len(self.filtrar(["Compra de tintas", "telemedicina"], termos=["tint*"])), 1)

    def test_exclui_termos(self):
        objetos = ["telemedicina humana", "telemedicina veterinária"]
        self.assertEqual(self.filtrar(objetos, termos=["telemedicina"], excluir=["veterinaria"]), [objetos[0]])

    def test_valor_minimo_mantem_sigiloso(self):
        editais = [pr.Edital.da_api(registro(i, "x", valor=v)) for i, v in enumerate([10, 500, 0, None], 1)]
        self.assertEqual([e.valor_estimado for e in pr.filtrar(editais, valor_min=100)], [500, 0, None])

    def test_remove_repetidos_e_ordena_por_prazo(self):
        a = pr.Edital.da_api(registro(1, "a", encerra="2027-02-01T09:00:00"))
        b = pr.Edital.da_api(registro(2, "b", encerra="2027-01-01T09:00:00"))
        c = pr.Edital.da_api(registro(3, "c", encerra=None))
        self.assertEqual([e.objeto for e in pr.filtrar([c, a, b, a])], ["b", "a", "c"])


class TestCliente(unittest.TestCase):
    def test_percorre_paginas_e_envia_parametros(self):
        with ServidorFalso(ok(registro(1, "a"), paginas=2), ok(registro(2, "b"), paginas=2)) as s:
            achados = list(s.cliente.abertas(date(2027, 1, 31), uf="SP", modalidade=6))
        self.assertEqual([e.objeto for e in achados], ["a", "b"])
        self.assertEqual([c["pagina"] for c in s.consultas], [["1"], ["2"]])
        self.assertEqual(s.consultas[0]["dataFinal"], ["20270131"])
        self.assertEqual(s.consultas[0]["uf"], ["SP"])
        self.assertEqual(s.consultas[0]["codigoModalidadeContratacao"], ["6"])

    def test_204_significa_sem_resultado(self):
        with ServidorFalso((204, "", {})) as s:
            self.assertEqual(list(s.cliente.abertas(date(2027, 1, 31))), [])

    def test_espera_o_tempo_pedido_no_429(self):
        with ServidorFalso((429, "<html>", {"Retry-After": "7"}), ok(registro(1, "a"))) as s:
            self.assertEqual(len(list(s.cliente.abertas(date(2027, 1, 31)))), 1)
            self.assertEqual(s.esperas, [7.0])

    def test_desiste_depois_das_tentativas(self):
        with ServidorFalso(*[(500, "", {})] * 3) as s:
            with self.assertRaisesRegex(pr.ErroPNCP, "3 tentativas"):
                list(s.cliente.abertas(date(2027, 1, 31)))

    def test_erro_de_parametro_nao_repete(self):
        with ServidorFalso((422, "Data inválida", {})) as s:
            with self.assertRaisesRegex(pr.ErroPNCP, "Data inválida"):
                list(s.cliente.abertas(date(2027, 1, 31)))
            self.assertEqual(len(s.consultas), 1)

    def test_monta_link_do_edital(self):
        edital = pr.Edital.da_api(registro(100, "a"))
        self.assertEqual(edital.link, "https://pncp.gov.br/app/editais/00394452000103/2026/100")

    def test_campos_ausentes_nao_quebram(self):
        edital = pr.Edital.da_api({"orgaoEntidade": None, "unidadeOrgao": None})
        self.assertEqual((edital.link, edital.orgao), ("", ""))


class TestSaida(unittest.TestCase):
    def test_valor_e_prazo_em_portugues(self):
        self.assertEqual(pr.formatar_valor(1234567.8), "R$ 1.234.567,80")
        self.assertEqual(pr.formatar_prazo("2027-01-10T09:00:00"), "10/01/2027 09:00")

    def test_csv_neutraliza_formula(self):
        linhas = list(csv.reader(io.StringIO(pr.como_csv([pr.Edital.da_api(registro(1, "=1+1"))]))))
        self.assertEqual(linhas[1][1], "'=1+1")


class TestTextoHostil(unittest.TestCase):
    """O texto dos editais vem de terceiros e não pode virar comando."""

    def edital(self, **campos):
        return pr.Edital.da_api({**registro(1, "x"), **campos})

    def test_remove_codigos_de_terminal(self):
        edital = self.edital(objetoCompra="a\x1b[2Jb\x07c\u202ed")
        self.assertEqual(edital.objeto, "a[2Jbcd")

    def test_markdown_nao_aceita_link_nem_html(self):
        texto = pr.como_markdown([self.edital(objetoCompra="](http://golpe.example) <img src=x>")])
        self.assertIn("\\]\\(http://golpe.example\\) &lt;img src=x&gt;", texto)

    def test_csv_neutraliza_formula_depois_de_tab(self):
        orgao = {"cnpj": "00394452000103", "razaoSocial": "\t=cmd|calc"}
        linhas = list(csv.reader(io.StringIO(pr.como_csv([self.edital(orgaoEntidade=orgao)]))))
        self.assertEqual(linhas[1][2], "'=cmd|calc")

    def test_link_so_com_partes_validas(self):
        self.assertEqual(self.edital(orgaoEntidade={"cnpj": "../../x?y="}).link, "")
        self.assertEqual(self.edital(sequencialCompra="1/../9").link, "")

    def test_so_aceita_https(self):
        for url in ("file:///etc/passwd", "http://pncp.gov.br"):
            with self.assertRaises(ValueError):
                pr.ClientePNCP(url)

    def test_resposta_fora_do_formato_vira_erro(self):
        with ServidorFalso((200, "[1, 2]", {})) as s:
            with self.assertRaisesRegex(pr.ErroPNCP, "formato inesperado"):
                list(s.cliente.abertas(date(2027, 1, 31)))


class TestComando(unittest.TestCase):
    def rodar(self, servidor, *args):
        saida, erros = io.StringIO(), io.StringIO()
        with redirect_stdout(saida), redirect_stderr(erros):
            codigo = pr.main(list(args), cliente=servidor.cliente)
        return codigo, saida.getvalue(), erros.getvalue()

    def test_novos_mostra_cada_edital_uma_vez(self):
        a, b = registro(1, "telemedicina A"), registro(2, "telemedicina B")
        with TemporaryDirectory() as pasta, ServidorFalso(ok(a), ok(a, b)) as s:
            args = ("telemedicina", "--novos", str(Path(pasta) / "vistos.json"), "--formato", "json")
            primeira = json.loads(self.rodar(s, *args)[1])
            segunda = json.loads(self.rodar(s, *args)[1])
        self.assertEqual([e["objeto"] for e in primeira], ["telemedicina A"])
        self.assertEqual([e["objeto"] for e in segunda], ["telemedicina B"])

    def test_avisa_quando_a_leitura_foi_parcial(self):
        with ServidorFalso(ok(registro(1, "telemedicina"), paginas=9)) as s:
            codigo, _, erros = self.rodar(s, "telemedicina", "--max-paginas", "1")
        self.assertEqual(codigo, 0)
        self.assertIn("1 de 9 páginas", erros)

    def test_falha_nao_grava_vistos(self):
        with TemporaryDirectory() as pasta, ServidorFalso(*[(503, "", {})] * 3) as s:
            vistos = Path(pasta) / "vistos.json"
            codigo, _, erros = self.rodar(s, "telemedicina", "--novos", str(vistos))
            self.assertFalse(vistos.exists())
        self.assertEqual(codigo, 1)
        self.assertIn("HTTP 503", erros)


if __name__ == "__main__":
    unittest.main()
