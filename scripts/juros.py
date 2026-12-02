"""Baixa do Banco Central (SGS) os juros de referência da renda fixa e grava data/juros.csv.

- CDI anualizado (série 4389): o que os bancos pagam no CDB a 100% do CDI.
- Selic meta (série 432): a taxa do Copom.

O painel usa o CDI como taxa de desconto sem risco (estilo Buffett, sem prêmio).
"""
import csv
import os

import requests

SERIES = {"cdi": 4389, "selic": 432}
URL = "https://api.bcb.gov.br/dados/serie/bcdata.sgs.{}/dados/ultimos/1?formato=json"


def ultimo(serie):
    r = requests.get(URL.format(serie), timeout=60)
    r.raise_for_status()
    d = r.json()[-1]
    return float(str(d["valor"]).replace(",", ".")), d["data"]


def main():
    linhas = []
    for nome, serie in SERIES.items():
        valor, data = ultimo(serie)
        linhas.append({"indicador": nome, "valor": round(valor, 2), "data": data})
    os.makedirs("data", exist_ok=True)
    with open("data/juros.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["indicador", "valor", "data"])
        w.writeheader()
        w.writerows(linhas)
    print(linhas)


if __name__ == "__main__":
    main()
