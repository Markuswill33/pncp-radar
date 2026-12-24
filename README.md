# pncp-radar

Encontra licitações abertas no [PNCP](https://pncp.gov.br) por palavra-chave, direto do terminal.

A API pública do PNCP não tem busca por texto. O `pncp-radar` lê as contratações que ainda recebem propostas, filtra pelo objeto e mostra primeiro as que encerram antes.

- Não precisa de chave de acesso nem de dependências (só Python 3.10 ou mais novo)
- Ignora acentos e maiúsculas
- Mostra só o que é novo desde a última consulta
- Exporta em texto, Markdown, CSV ou JSON

## Instalação

```bash
pip install git+https://github.com/Markuswill33/pncp-radar
```

## Uso

```bash
# Telemedicina em São Paulo, com propostas até os próximos 30 dias
pncp-radar "telemedicina,telessaúde" --uf SP

# Aceita qualquer terminação com * e descarta termos
pncp-radar "telemedic*,teleconsult*" --excluir "veterinária"

# Só pregão eletrônico acima de R$ 100 mil, em planilha
pncp-radar "software" --modalidade 6 --valor-min 100000 --formato csv --saida editais.csv

# Só o que ainda não apareceu, bom para rodar todo dia
pncp-radar "telemedicina" --novos vistos.json
```

`pncp-radar --help` lista todas as opções e os códigos de modalidade.

### Em Python

```python
from datetime import date, timedelta
from pncp_radar import ClientePNCP, filtrar

abertas = ClientePNCP().abertas(date.today() + timedelta(days=15), uf="RS")
for edital in filtrar(abertas, termos=["telemedicina"]):
    print(edital.encerramento, edital.orgao, edital.link)
```

## Limites

- A consulta sem `--uf` lê o Brasil todo e pode demorar bastante. Comece por um estado.
- O programa espera um segundo entre páginas e recua quando o PNCP pede (HTTP 429).
- A busca olha só o objeto da contratação, não o texto dos anexos.
- Editais sem valor estimado continuam na lista mesmo com `--valor-min`.
- Confira sempre prazo e condições no edital oficial.

## Contribuir

Correções e ideias são bem-vindas por issue ou pull request. Para rodar os testes:

```bash
python -m unittest
```

Este projeto não tem vínculo com o PNCP nem com o governo federal.

## Licença

[MIT](LICENSE)
