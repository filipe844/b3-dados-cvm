"""Juros de referência para o preço justo, gravados em data/juros.csv.

Taxa de desconto (decisão do Filipe em 01/12/2026, estilo Buffett, sem prêmio):
    juro real do Tesouro IPCA+ mais longo (Tesouro Transparente)
    composto com a inflação esperada de longo prazo (boletim Focus, Banco Central).

Também grava CDI e Selic do Banco Central e a taxa do Tesouro Prefixado mais longo, para o painel preencher sozinho.
"""
import csv
import io
import os
from datetime import datetime

import requests

SGS = "https://api.bcb.gov.br/dados/serie/bcdata.sgs.{}/dados/ultimos/1?formato=json"
TESOURO = ("https://www.tesourotransparente.gov.br/ckan/dataset/df56aa42-484a-4a59-8184-7676580c81e3/"
           "resource/796d2059-14e9-44e3-80c9-2d9e30b405c1/download/PrecoTaxaTesouroDireto.csv")
FOCUS = ("https://olinda.bcb.gov.br/olinda/servico/Expectativas/versao/v1/odata/ExpectativasMercadoAnuais"
         "?$top=200&$filter=Indicador%20eq%20'IPCA'&$orderby=Data%20desc&$format=json"
         "&$select=Indicador,Data,DataReferencia,Mediana,baseCalculo")
HEAD = {"User-Agent": "Mozilla/5.0 (painel-b3; contato via github filipe844)"}


def num(s):
    return float(str(s).replace(".", "").replace(",", ".")) if "," in str(s) else float(s)


def sgs(serie):
    r = requests.get(SGS.format(serie), timeout=60, headers=HEAD)
    r.raise_for_status()
    d = r.json()[-1]
    return float(str(d["valor"]).replace(",", ".")), d["data"]


def tesouro():
    r = requests.get(TESOURO, timeout=300, headers=HEAD)
    r.raise_for_status()
    texto = r.content.decode("latin-1")
    return list(csv.DictReader(io.StringIO(texto), delimiter=";"))


def mais_longo(linhas, tipo):
    """Taxa do título mais longo de um tipo, na data-base mais recente do arquivo."""
    dt = lambda s: datetime.strptime(s, "%d/%m/%Y")
    tt = [l for l in linhas if l["Tipo Titulo"].strip() == tipo]
    base = max(dt(l["Data Base"]) for l in tt)
    hoje = [l for l in tt if dt(l["Data Base"]) == base]
    longo = max(hoje, key=lambda l: dt(l["Data Vencimento"]))
    taxa = num(longo["Taxa Compra Manha"]) or num(longo["Taxa Venda Manha"])
    return taxa, longo["Data Vencimento"], base.strftime("%d/%m/%Y")


def inflacao_longa():
    r = requests.get(FOCUS, timeout=60, headers=HEAD)
    r.raise_for_status()
    v = [x for x in r.json()["value"] if int(x.get("baseCalculo", 0)) == 0]
    ultima = max(x["Data"] for x in v)
    v = [x for x in v if x["Data"] == ultima]
    longe = max(v, key=lambda x: int(x["DataReferencia"]))
    return float(longe["Mediana"]), longe["DataReferencia"], ultima


def anterior():
    """Valores gravados na execução anterior, para não perder um indicador quando a fonte falha."""
    try:
        with open("data/juros.csv") as f:
            return {l["indicador"]: l for l in csv.DictReader(f)}
    except FileNotFoundError:
        return {}


def main():
    velho = anterior()
    linhas = []
    for nome, serie in {"cdi": 4389, "selic": 432}.items():
        try:
            valor, data = sgs(serie)
            linhas.append({"indicador": nome, "valor": round(valor, 2), "data": data})
        except Exception as e:  # noqa: BLE001
            print("falhou", nome, e)
            if nome in velho:  # mantém o último valor bom (o painel usa o CDI como taxa padrão)
                linhas.append(velho[nome])
    # 07/12/2026 (decisão do Filipe): sempre que uma fonte falhar, mantém o último valor bom de cada indicador.
    def guarda(nome, valor, data):
        linhas.append({"indicador": nome, "valor": round(valor, 2), "data": data})

    def antigo(nome, e):
        print("falhou", nome, e)
        if nome in velho:
            linhas.append(velho[nome])

    tes = None
    try:
        tes = tesouro()
    except Exception as e:  # noqa: BLE001
        print("falhou Tesouro Transparente", e)
    real = infl = None
    try:
        real, venc, dbase = mais_longo(tes, "Tesouro IPCA+")
        guarda("ipca_longo_real", real, f"{dbase} (venc. {venc})")
    except Exception as e:  # noqa: BLE001
        antigo("ipca_longo_real", e)
    try:
        infl, ano, dfocus = inflacao_longa()
        guarda("inflacao_longa", infl, f"Focus {dfocus} para {ano}")
    except Exception as e:  # noqa: BLE001
        antigo("inflacao_longa", e)
    if real is not None and infl is not None:
        guarda("taxa_desconto", ((1 + real / 100) * (1 + infl / 100) - 1) * 100, dbase)
    else:
        antigo("taxa_desconto", "falta Tesouro IPCA+ ou Focus")
    try:
        # 07/12/2026 (pedido do Filipe): o painel preenche sozinho a taxa do Tesouro Prefixado.
        pre, vpre, dpre = mais_longo(tes, "Tesouro Prefixado")
        guarda("prefixado_longo", pre, f"{dpre} (venc. {vpre})")
    except Exception as e:  # noqa: BLE001
        antigo("prefixado_longo", e)
    os.makedirs("data", exist_ok=True)
    with open("data/juros.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["indicador", "valor", "data"])
        w.writeheader()
        w.writerows(linhas)
    print(linhas)


if __name__ == "__main__":
    main()
